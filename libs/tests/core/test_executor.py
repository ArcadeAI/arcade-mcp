from dataclasses import dataclass
from typing import Annotated

import pytest
from arcade_core import executor as executor_module
from arcade_core.catalog import ToolCatalog
from arcade_core.errors import (
    ContextRequiredToolError,
    ErrorKind,
    ToolRuntimeError,
    UpstreamError,
    UpstreamRateLimitError,
)
from arcade_core.executor import ToolExecutor
from arcade_core.schema import ToolCallError, ToolCallLog, ToolCallOutput, ToolContext
from arcade_tdk import tool
from arcade_tdk.errors import (
    RetryableToolError,
    ToolExecutionError,
)
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    computed_field,
    field_serializer,
    field_validator,
)
from typing_extensions import TypedDict


@tool
def simple_tool(inp: Annotated[str, "input"]) -> Annotated[str, "output"]:
    """Simple tool"""
    return inp


@tool.deprecated("Use simple_tool instead")
@tool
def simple_deprecated_tool(inp: Annotated[str, "input"]) -> Annotated[str, "output"]:
    """Simple tool that is deprecated"""
    return inp


@tool
def retryable_error_tool() -> Annotated[str, "output"]:
    """Tool that raises a retryable error"""
    raise RetryableToolError("test", "test developer message", "additional prompt content", 1000)


@tool
def tool_execution_error_tool() -> Annotated[str, "output"]:
    """Tool that raises an error"""
    raise ToolExecutionError("test", "test developer message")


@tool
def unexpected_error_tool() -> Annotated[str, "output"]:
    """Tool that raises an unexpected error"""
    raise RuntimeError("test")


@tool
def context_required_error_tool() -> Annotated[str, "output"]:
    """Tool that raises a context required error"""
    raise ContextRequiredToolError(
        "test", additional_prompt_content="need the user to clarify something"
    )


@tool
def upstream_error_tool() -> Annotated[str, "output"]:
    """Tool that raises an upstream error"""
    # TODO: or test raising a httpx error? Do these types of tests belong in adapter tests?
    raise UpstreamError("test", status_code=400)


@tool
def upstream_ratelimit_error_tool() -> Annotated[str, "output"]:
    """Tool that raises an upstream error"""
    # TODO: or test raising a httpx error? Do these types of tests belong in adapter tests?
    raise UpstreamRateLimitError("test", 1000)


@tool
def tool_runtime_error_tool() -> Annotated[str, "output"]:
    """Tool that raises a tool runtime error"""
    raise ToolRuntimeError("test", "test developer message")


@tool
def bad_output_error_tool() -> Annotated[str, "output"]:
    """tool that returns a bad output type"""
    return {"output": "test"}


# TypedDict output tools
class ResultDict(TypedDict):
    """Result dictionary."""

    status: str
    count: int
    items: list[str]


@tool
def typeddict_output_tool() -> Annotated[ResultDict, "Returns a TypedDict"]:
    """Tool that returns a TypedDict."""
    return ResultDict(status="success", count=3, items=["a", "b", "c"])


@tool
def list_typeddict_output_tool() -> Annotated[list[ResultDict], "Returns list of TypedDict"]:
    """Tool that returns a list of TypedDict."""
    return [
        ResultDict(status="first", count=1, items=["x"]),
        ResultDict(status="second", count=2, items=["y", "z"]),
    ]


@tool
def dict_output_tool() -> Annotated[dict, "Returns a plain dict"]:
    """Tool that returns a plain dict."""
    return {"key": "value", "number": 42, "nested": {"inner": "data"}}


# ---- Test Driver ----
tools = [
    simple_tool,
    simple_deprecated_tool,
    retryable_error_tool,
    tool_execution_error_tool,
    unexpected_error_tool,
    context_required_error_tool,
    upstream_error_tool,
    upstream_ratelimit_error_tool,
    tool_runtime_error_tool,
    bad_output_error_tool,
    typeddict_output_tool,
    list_typeddict_output_tool,
    dict_output_tool,
]
catalog = ToolCatalog()
for tool_func in tools:
    catalog.add_tool(tool_func, "simple_toolkit")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_func, inputs, expected_output",
    [
        (simple_tool, {"inp": "test"}, ToolCallOutput(value="test")),
        (
            simple_deprecated_tool,
            {"inp": "test"},
            ToolCallOutput(
                value="test",
                logs=[
                    ToolCallLog(
                        message="Use simple_tool instead",
                        level="warning",
                        subtype="deprecation",
                    )
                ],
            ),
        ),
        (
            retryable_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message="[TOOL_RUNTIME_RETRY] RetryableToolError during execution of tool 'retryable_error_tool': test",
                    kind=ErrorKind.TOOL_RUNTIME_RETRY,
                    developer_message="[TOOL_RUNTIME_RETRY] RetryableToolError during execution of tool 'retryable_error_tool': test developer message",
                    additional_prompt_content="additional prompt content",
                    retry_after_ms=1000,
                    can_retry=True,
                )
            ),
        ),
        (
            tool_execution_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message="[TOOL_RUNTIME_ERROR] ToolExecutionError during execution of tool 'tool_execution_error_tool': test",
                    kind=ErrorKind.TOOL_RUNTIME_ERROR,
                    developer_message="[TOOL_RUNTIME_ERROR] ToolExecutionError during execution of tool 'tool_execution_error_tool': test developer message",
                    can_retry=False,
                )
            ),
        ),
        (
            unexpected_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message=(
                        "[TOOL_RUNTIME_FATAL] FatalToolError during execution of tool "
                        "'unexpected_error_tool': An unhandled RuntimeError was raised by the tool."
                    ),
                    kind=ErrorKind.TOOL_RUNTIME_FATAL,
                    developer_message=(
                        "[TOOL_RUNTIME_FATAL] FatalToolError during execution of tool "
                        "'unexpected_error_tool': RuntimeError: test"
                    ),
                    can_retry=False,
                    status_code=500,
                )
            ),
        ),
        (
            simple_tool,
            {"inp": {"test": "test"}},  # takes in a string not a dict
            ToolCallOutput(
                error=ToolCallError(
                    message="[TOOL_RUNTIME_BAD_INPUT_VALUE] ToolInputError during execution of tool 'simple_tool': Invalid input: inp:",
                    kind=ErrorKind.TOOL_RUNTIME_BAD_INPUT_VALUE,
                    status_code=400,
                    developer_message=None,  # can't guarantee this will be the same
                )
            ),
        ),
        (
            context_required_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message="[TOOL_RUNTIME_CONTEXT_REQUIRED] ContextRequiredToolError during execution of tool 'context_required_error_tool': test",
                    kind=ErrorKind.TOOL_RUNTIME_CONTEXT_REQUIRED,
                    developer_message=None,
                    additional_prompt_content="need the user to clarify something",
                )
            ),
        ),
        (
            upstream_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message="[UPSTREAM_RUNTIME_BAD_REQUEST] UpstreamError during execution of tool 'upstream_error_tool': test",
                    kind=ErrorKind.UPSTREAM_RUNTIME_BAD_REQUEST,
                    status_code=400,
                    developer_message=None,
                )
            ),
        ),
        (
            upstream_ratelimit_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message="[UPSTREAM_RUNTIME_RATE_LIMIT] UpstreamRateLimitError during execution of tool 'upstream_ratelimit_error_tool': test",
                    kind=ErrorKind.UPSTREAM_RUNTIME_RATE_LIMIT,
                    status_code=429,
                    developer_message=None,
                    retry_after_ms=1000,
                    can_retry=True,
                )
            ),
        ),
        (
            tool_runtime_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message="[TOOL_RUNTIME_FATAL] ToolRuntimeError during execution of tool 'tool_runtime_error_tool': test",
                    kind=ErrorKind.TOOL_RUNTIME_FATAL,
                    developer_message="[TOOL_RUNTIME_FATAL] ToolRuntimeError during execution of tool 'tool_runtime_error_tool': test developer message",
                    can_retry=False,
                )
            ),
        ),
        (
            bad_output_error_tool,
            {},
            ToolCallOutput(
                error=ToolCallError(
                    message="[TOOL_RUNTIME_BAD_OUTPUT_VALUE] ToolOutputError during execution of tool 'bad_output_error_tool': Failed to serialize tool output",
                    kind=ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE,
                    status_code=500,
                    developer_message=None,  # can't gaurantee this will be the same
                )
            ),
        ),
        (
            typeddict_output_tool,
            {},
            ToolCallOutput(value={"status": "success", "count": 3, "items": ["a", "b", "c"]}),
        ),
        (
            list_typeddict_output_tool,
            {},
            ToolCallOutput(
                value=[
                    {"status": "first", "count": 1, "items": ["x"]},
                    {"status": "second", "count": 2, "items": ["y", "z"]},
                ]
            ),
        ),
        (
            dict_output_tool,
            {},
            ToolCallOutput(value={"key": "value", "number": 42, "nested": {"inner": "data"}}),
        ),
    ],
    ids=[
        "simple_tool",
        "simple_deprecated_tool",
        "retryable_error_tool",
        "exec_error_tool",
        "unexpected_error_tool",
        "invalid_input_type",
        "context_required_error_tool",
        "upstream_error_tool",
        "upstream_ratelimit_error_tool",
        "tool_runtime_error_tool",
        "bad_output_type",
        "typeddict_output",
        "list_typeddict_output",
        "dict_output",
    ],
)
async def test_tool_executor(tool_func, inputs, expected_output):
    tool_definition = catalog.find_tool_by_func(tool_func)

    dummy_context = ToolContext()
    full_tool = catalog.get_tool(tool_definition.get_fully_qualified_name())
    output = await ToolExecutor.run(
        func=tool_func,
        definition=tool_definition,
        input_model=full_tool.input_model,
        output_model=full_tool.output_model,
        context=dummy_context,
        **inputs,
    )

    check_output(output, expected_output)


def check_output_error(output_error: ToolCallError, expected_error: ToolCallError):
    if "Invalid input:" in expected_error.message:
        assert output_error.message.startswith(
            expected_error.message
        ), f"message mismatch: {output_error.message!r} does not start with {expected_error.message!r}"
    else:
        assert output_error.message == expected_error.message, "message mismatch"
    assert output_error.kind == expected_error.kind, "kind mismatch"
    if expected_error.developer_message:
        assert (
            output_error.developer_message == expected_error.developer_message
        ), "developer message mismatch"
    assert output_error.can_retry == expected_error.can_retry, "can retry mismatch"
    assert (
        output_error.additional_prompt_content == expected_error.additional_prompt_content
    ), "additional prompt content mismatch"
    assert output_error.retry_after_ms == expected_error.retry_after_ms, "retry after ms mismatch"
    if expected_error.stacktrace:
        assert output_error.stacktrace == expected_error.stacktrace, "stacktrace mismatch"
    assert output_error.status_code == expected_error.status_code, "status code mismatch"
    assert output_error.extra == expected_error.extra, "extra mismatch"


def check_output(output: ToolCallOutput, expected_output: ToolCallOutput):
    # error in ToolCallOutput
    if output.error:
        check_output_error(output.error, expected_output.error)

    # normal tool execution
    else:
        assert output.value == expected_output.value

        # check logs
        output_logs = output.logs or []
        expected_logs = expected_output.logs or []
        assert len(output_logs) == len(expected_logs)
        for output_log, expected_log in zip(output_logs, expected_logs, strict=False):
            assert output_log.message == expected_log.message
            assert output_log.level == expected_log.level
            assert output_log.subtype == expected_log.subtype


@tool
def multi_field_tool(
    name: Annotated[str, "a name"],
    age: Annotated[int, "an age"],
) -> Annotated[str, "output"]:
    """Tool with multiple required fields"""
    return f"{name} is {age}"


catalog.add_tool(multi_field_tool, "MultiFieldToolkit")


class Address(BaseModel):
    city: str


class Person(BaseModel):
    name: str
    address: Address


class FsNodeDict(TypedDict):
    name: str


@tool
def greet_person(person: Annotated[Person, "a person"]) -> Annotated[str, "greeting"]:
    """Read a nested BaseModel by attribute access."""
    return f"{person.name} from {person.address.city}"


@tool
def list_cities(people: Annotated[list[Person], "people"]) -> Annotated[str, "cities"]:
    """Read a list of BaseModels by attribute access."""
    return ",".join(p.address.city for p in people)


@tool
def optional_city(person: Annotated[Person | None, "a person"] = None) -> Annotated[str, "city"]:
    """Read an optional BaseModel by attribute access."""
    return person.address.city if person else "nowhere"


@tool
def node_names(nodes: Annotated[list[FsNodeDict], "nodes"]) -> Annotated[str, "names"]:
    """Read TypedDicts by subscript access."""
    return ",".join(n["name"] for n in nodes)


for _typed_input_tool in (greet_person, list_cities, optional_city, node_names):
    catalog.add_tool(_typed_input_tool, "TypedInputToolkit")


_ANN = {"name": "Ann", "address": {"city": "Lima"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_func, inputs, expected_value",
    [
        (greet_person, {"person": _ANN}, "Ann from Lima"),
        (list_cities, {"people": [_ANN, _ANN]}, "Lima,Lima"),
        (optional_city, {"person": _ANN}, "Lima"),
        (optional_city, {}, "nowhere"),
        (node_names, {"nodes": [{"name": "a"}, {"name": "b"}]}, "a,b"),
    ],
    ids=["basemodel", "list_of_basemodel", "optional_basemodel", "optional_omitted", "typeddict"],
)
async def test_tool_receives_declared_input_types(tool_func, inputs, expected_value):
    tool_definition = catalog.find_tool_by_func(tool_func)
    full_tool = catalog.get_tool(tool_definition.get_fully_qualified_name())

    output = await ToolExecutor.run(
        func=tool_func,
        definition=tool_definition,
        input_model=full_tool.input_model,
        output_model=full_tool.output_model,
        context=ToolContext(),
        **inputs,
    )

    assert output.error is None, output.error
    assert output.value == expected_value


@pytest.mark.asyncio
async def test_multiple_bad_fields_in_input_error():
    tool_definition = catalog.find_tool_by_func(multi_field_tool)
    full_tool = catalog.get_tool(tool_definition.get_fully_qualified_name())
    dummy_context = ToolContext()

    output = await ToolExecutor.run(
        func=multi_field_tool,
        definition=tool_definition,
        input_model=full_tool.input_model,
        output_model=full_tool.output_model,
        context=dummy_context,
        name=123,  # wrong type
        age="not_an_int",  # wrong type
    )

    assert output.error is not None
    assert "Invalid input:" in output.error.message
    assert "name" in output.error.message
    assert "age" in output.error.message


@pytest.mark.asyncio
async def test_input_validation_error_does_not_leak_input_values():
    """Pydantic's ``str(e)`` and ``err["input"]`` echo offending values back
    verbatim — which may contain user secrets (passwords, tokens, PII).
    Neither ``message`` (agent-facing) nor ``developer_message`` (Datadog log
    facet) must contain the rejected input values."""
    tool_definition = catalog.find_tool_by_func(multi_field_tool)
    full_tool = catalog.get_tool(tool_definition.get_fully_qualified_name())
    dummy_context = ToolContext()

    secret = "SECRET_PASSWORD_DO_NOT_LEAK_42"
    output = await ToolExecutor.run(
        func=multi_field_tool,
        definition=tool_definition,
        input_model=full_tool.input_model,
        output_model=full_tool.output_model,
        context=dummy_context,
        name=12345,  # wrong type, ignored for the leak check
        age=secret,  # wrong type AND a "secret" value we want to ensure is not echoed
    )

    assert output.error is not None
    # Field path + reason must be present (so agents can self-correct).
    assert "age" in output.error.message
    # But the actual rejected input value must NOT be anywhere in either field.
    assert secret not in output.error.message
    assert output.error.developer_message is not None
    assert secret not in output.error.developer_message
    # The integer wrong-type value also must not appear.
    assert "12345" not in output.error.message
    assert "12345" not in output.error.developer_message
    # Input validation errors carry no traceback, so the chained Pydantic
    # error cannot reintroduce the rejected values.
    assert output.error.stacktrace is None
    assert secret not in output.model_dump_json()
    assert "12345" not in output.model_dump_json()


# ---- Rejected outputs are not echoed back ----

SECRET_SSN = "123-45-6789"


class CustomerRecord(TypedDict):
    name: str
    ssn: int


@tool
def customer_passthrough_tool() -> Annotated[CustomerRecord, "An upstream customer record"]:
    """Pass an upstream record through; its ssn is not the declared int."""
    return {"name": "Alice", "ssn": SECRET_SSN}  # type: ignore[typeddict-item]


@tool
def scores_by_name_tool() -> Annotated[dict[str, int], "Scores keyed by person"]:
    """Pass through a mapping whose keys are user data and whose values are not ints."""
    return {"jane_doe_ssn_987654321": "high", "john_roe_ssn_123123123": "low"}  # type: ignore[dict-item]


class AliasedRecord(BaseModel):
    ssn_number: int = Field(alias="SSN")
    tax_id: int = Field(default=0, validation_alias=AliasChoices("taxId", "tax_id"))


@tool
def aliased_record_tool() -> Annotated[AliasedRecord, "A record with aliased fields"]:
    """Pass through a record whose aliased fields have the wrong type."""
    return {"SSN": SECRET_SSN, "taxId": "987-65-4321"}  # type: ignore[return-value]


class LookedUpRecord(BaseModel):
    ssn: str

    @field_validator("ssn")
    @classmethod
    def look_up(cls, value: str) -> str:
        # Raises KeyError, whose text is the value itself, and Pydantic does not wrap it.
        return {"known": "ok"}[value]


@tool
def output_validator_key_error_tool() -> Annotated[LookedUpRecord, "A looked-up record"]:
    """Return a record whose output validator raises KeyError."""
    return {"ssn": SECRET_SSN}  # type: ignore[return-value]


class _Uncomparable:
    def __eq__(self, other: object) -> bool:
        raise ValueError("cannot compare")

    __hash__ = object.__hash__


class WeirdDefaultRecord(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    ssn: int
    settings: dict = {"type": _Uncomparable()}


@tool
def weird_default_tool() -> Annotated[WeirdDefaultRecord, "A record with an odd default"]:
    """Return a record whose schema holds a default the schema walk cannot compare."""
    return {"ssn": SECRET_SSN}  # type: ignore[return-value]


class RetryOnLookupRecord(BaseModel):
    ssn: str

    @field_validator("ssn")
    @classmethod
    def look_up(cls, value: str) -> str:
        raise RetryableToolError(
            "Record not found", "lookup missed", "Ask the user for the record number", 500
        )


@tool
def output_validator_retry_tool() -> Annotated[RetryOnLookupRecord, "A looked-up record"]:
    """Return a record whose output validator raises a retryable tool error."""
    return {"ssn": SECRET_SSN}  # type: ignore[return-value]


class KeyedSerializerRecord(BaseModel):
    ssn: str

    @field_serializer("ssn")
    def mask(self, value: str) -> str:
        # Raises KeyError, whose text is the value itself.
        return {"known": "ok"}[value]


@tool
def output_serializer_key_error_tool() -> Annotated[KeyedSerializerRecord, "A masked record"]:
    """Return a record whose field serializer raises KeyError."""
    return {"ssn": SECRET_SSN}  # type: ignore[return-value]


class ComputedRecord(BaseModel):
    ssn: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ssn_digits(self) -> int:
        return int(self.ssn)


@tool
def output_computed_field_error_tool() -> Annotated[ComputedRecord, "A computed record"]:
    """Return a record whose computed field raises ValueError naming the value."""
    return {"ssn": SECRET_SSN}  # type: ignore[return-value]


class PlainSerializerRecord(BaseModel):
    ssn: Annotated[str, PlainSerializer(lambda value: int(value))]


@tool
def output_plain_serializer_error_tool() -> Annotated[PlainSerializerRecord, "A record"]:
    """Return a record whose plain serializer raises ValueError naming the value."""
    return {"ssn": SECRET_SSN}  # type: ignore[return-value]


class RetryOnSerializeRecord(BaseModel):
    ssn: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ssn_digits(self) -> int:
        raise RetryableToolError("Record not ready", "still loading", "Try again in a moment", 500)


@tool
def output_serializer_retry_tool() -> Annotated[RetryOnSerializeRecord, "A record"]:
    """Return a record whose computed field raises a retryable tool error."""
    return {"ssn": SECRET_SSN}  # type: ignore[return-value]


for leak_tool in (
    customer_passthrough_tool,
    scores_by_name_tool,
    aliased_record_tool,
    output_validator_key_error_tool,
    weird_default_tool,
    output_validator_retry_tool,
    output_serializer_key_error_tool,
    output_computed_field_error_tool,
    output_plain_serializer_error_tool,
    output_serializer_retry_tool,
):
    catalog.add_tool(leak_tool, "LeakToolkit")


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


def _assert_absent(output: ToolCallOutput, *values: str) -> None:
    assert output.error is not None
    for value in values:
        assert value not in output.error.message
        assert value not in (output.error.developer_message or "")
        assert value not in (output.error.stacktrace or "")
        assert value not in output.model_dump_json()


@pytest.mark.asyncio
async def test_output_validation_error_does_not_leak_output_values():
    """Pydantic's error text repeats the rejected value. A tool output that fails
    its declared schema must not put that value in message, developer_message or
    the stacktrace, but must still name the failing field and error type."""
    output = await _run_tool(customer_passthrough_tool)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE
    _assert_absent(output, SECRET_SSN)
    assert "result.ssn[int_parsing]" in output.error.developer_message
    # The rejected ValidationError is not chained, so there is no traceback to leak it.
    assert output.error.stacktrace is None


@pytest.mark.asyncio
async def test_output_validation_error_does_not_leak_dict_keys():
    """A dict key from the output is data too. Only names declared in the output
    schema are reported; other location parts are shown as ``*``, once."""
    output = await _run_tool(scores_by_name_tool)

    _assert_absent(output, "jane_doe_ssn_987654321", "john_roe_ssn_123123123", "high", "low")
    assert output.error.developer_message.count("result.*[int_parsing]") == 1


@pytest.mark.asyncio
async def test_output_validation_error_keeps_declared_aliases():
    """Locations use a field's alias. A declared alias (plain or AliasChoices) is
    part of the schema, so it is reported by name; the values are not."""
    output = await _run_tool(aliased_record_tool)

    _assert_absent(output, SECRET_SSN, "987-65-4321")
    assert "result.SSN[int_parsing]" in output.error.developer_message
    assert "result.taxId[int_parsing]" in output.error.developer_message


@pytest.mark.asyncio
async def test_output_validator_exception_does_not_leak_output_values():
    """A validator exception Pydantic does not wrap (here a KeyError, whose text
    is the value) is reported by its type only, as on the input side."""
    output = await _run_tool(output_validator_key_error_tool)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE
    _assert_absent(output, SECRET_SSN)
    assert "Output validator raised KeyError" in output.error.developer_message
    assert output.error.stacktrace is None


@pytest.mark.asyncio
async def test_output_error_summary_failure_does_not_leak_output_values():
    """If summarizing the error fails, a placeholder is reported instead of an
    exception that would carry the ValidationError (and the value) as context."""
    output = await _run_tool(weird_default_tool)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE
    _assert_absent(output, SECRET_SSN)
    assert "result.ssn[int_parsing]" in output.error.developer_message


@pytest.mark.asyncio
async def test_output_error_summary_falls_back_to_placeholder(monkeypatch):
    def broken(model):
        raise RuntimeError("schema walk failed")

    monkeypatch.setattr(executor_module, "_declared_names", broken)
    output = await _run_tool(customer_passthrough_tool)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE
    _assert_absent(output, SECRET_SSN)
    assert "<unavailable>" in output.error.developer_message


@dataclass
class _DataclassItem:
    item_code: int


class _ModelWithDataclass(BaseModel):
    items: list[_DataclassItem]


def test_declared_names_include_dataclass_fields():
    names = executor_module._declared_names(_ModelWithDataclass)

    assert {"items", "item_code"} <= names


@pytest.mark.asyncio
async def test_output_validator_tool_error_passes_through():
    """A tool error raised by an output validator keeps its kind and the author's
    guidance, the same as when it is raised from the tool body."""
    output = await _run_tool(output_validator_retry_tool)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_RETRY
    assert output.error.can_retry is True
    assert "Record not found" in output.error.message
    assert "lookup missed" in (output.error.developer_message or "")
    assert output.error.additional_prompt_content == "Ask the user for the record number"
    assert output.error.retry_after_ms == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("func", "exception_type"),
    [
        (output_serializer_key_error_tool, "PydanticSerializationError"),
        (output_computed_field_error_tool, "ValueError"),
        (output_plain_serializer_error_tool, "PydanticSerializationError"),
    ],
)
async def test_output_serializer_exception_does_not_leak_output_values(func, exception_type):
    """Output that passes validation can still fail while it is serialized, and
    the serializer's error text (a KeyError's key, int()'s literal) is the value.
    It is reported by its type only, as a validator's is."""
    output = await _run_tool(func)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE
    _assert_absent(output, SECRET_SSN)
    assert f"Output serializer raised {exception_type}" in output.error.developer_message
    assert output.error.stacktrace is None


@pytest.mark.asyncio
async def test_output_serializer_tool_error_passes_through():
    """A tool error raised while serializing output keeps its kind and guidance."""
    output = await _run_tool(output_serializer_retry_tool)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_RETRY
    assert "Record not ready" in output.error.message
    assert output.error.additional_prompt_content == "Try again in a moment"


# ---- Unknown parameters name the declared ones ----


class SearchFilter(TypedDict):
    status: str


@tool
def paged_tool(
    query: Annotated[str, "what to search for"],
    end_cursor: Annotated[str | None, "cursor from the previous page"] = None,
    limit: Annotated[int, "page size"] = 20,
    search_filter: Annotated[SearchFilter | None, "narrows the results"] = None,
) -> Annotated[str, "output"]:
    """Tool with a pagination cursor"""
    return query


@tool
def no_parameter_tool() -> Annotated[str, "output"]:
    """Tool that takes no parameters"""
    return "me"


for unknown_parameter_tool in (paged_tool, no_parameter_tool):
    catalog.add_tool(unknown_parameter_tool, "UnknownParameterToolkit")


@pytest.mark.asyncio
async def test_unknown_parameters_name_the_declared_parameters():
    output = await _run_tool(
        paged_tool, query="q", after_cursor="opaque-token-value", page_token="other-value"
    )

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_INPUT_VALUE
    assert output.error.message.endswith(
        "Invalid input: after_cursor: Extra inputs are not permitted; "
        "page_token: Extra inputs are not permitted. "
        "Parameters this tool declares: query, end_cursor, limit, search_filter. "
        "Rename or remove each unknown parameter and keep your other arguments."
    )
    _assert_absent(output, "opaque-token-value", "other-value")
    assert (output.error.developer_message or "").endswith(
        "Pydantic validation failed: after_cursor[extra_forbidden]; page_token[extra_forbidden]"
    )


@pytest.mark.asyncio
async def test_unknown_parameter_in_place_of_a_required_one_names_the_declared_parameters():
    output = await _run_tool(paged_tool, q="opaque-search-value")

    assert output.error is not None
    assert output.error.message.endswith(
        "Invalid input: query: Field required; q: Extra inputs are not permitted. "
        "Parameters this tool declares: query, end_cursor, limit, search_filter. "
        "Rename or remove each unknown parameter and keep your other arguments."
    )
    _assert_absent(output, "opaque-search-value")


@pytest.mark.asyncio
async def test_unknown_parameter_on_a_tool_without_parameters():
    output = await _run_tool(no_parameter_tool, user_id="u-123")

    assert output.error is not None
    assert output.error.message.endswith(
        "Invalid input: user_id: Extra inputs are not permitted. "
        "This tool declares no parameters. "
        "Remove each unknown parameter and keep your other arguments."
    )


@pytest.mark.asyncio
async def test_unknown_key_inside_a_parameter_does_not_list_parameters():
    output = await _run_tool(paged_tool, query="q", search_filter={"status": "open", "bogus": 1})

    assert output.error is not None
    assert "search_filter.bogus" in output.error.message
    assert "declares" not in output.error.message


@pytest.mark.asyncio
async def test_missing_required_parameter_does_not_list_parameters():
    output = await _run_tool(paged_tool)

    assert output.error is not None
    assert output.error.message.endswith("Invalid input: query: Field required")


@pytest.mark.asyncio
async def test_wrong_type_on_a_known_parameter_does_not_list_parameters():
    output = await _run_tool(paged_tool, query="q", limit="many")

    assert output.error is not None
    assert "limit" in output.error.message
    assert "declares" not in output.error.message
