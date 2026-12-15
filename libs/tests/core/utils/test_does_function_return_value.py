import pytest
from arcade_core.catalog import ToolCatalog
from arcade_core.utils import does_function_return_value
from arcade_tdk import tool


def sync_with_nested_def():
    def helper():
        return 1

    helper()


async def async_with_nested_defs():
    async def helper():
        return 1

    class Inner:
        def method(self):
            return 1

    await helper()
    Inner()


def deeply_nested_return():
    def outer():
        def inner():
            return 1

        return inner

    outer()


def direct_return_with_nested_def():
    def helper():
        return 1

    return helper()


async def async_direct_return_with_nested_class():
    class Inner:
        def method(self):
            return 1

    return Inner()


def return_in_if():
    def helper():
        pass

    if helper() is None:
        return "x"


def return_in_try():
    def helper():
        pass

    try:
        helper()
    except ValueError:
        return 1
    finally:
        pass


def return_in_for():
    def helper():
        pass

    for _ in range(3):
        helper()
        return 1


def return_in_while():
    while True:
        return 1


def return_in_with():
    from contextlib import nullcontext

    with nullcontext():
        return 1


def bare_return():
    return


def explicit_return_none():
    return None


def no_return():
    pass


@pytest.mark.parametrize(
    "func",
    [
        sync_with_nested_def,
        async_with_nested_defs,
        deeply_nested_return,
        bare_return,
        no_return,
    ],
)
def test_returns_false(func):
    assert does_function_return_value(func) is False


@pytest.mark.parametrize(
    "func",
    [
        direct_return_with_nested_def,
        async_direct_return_with_nested_class,
        return_in_if,
        return_in_try,
        return_in_for,
        return_in_while,
        return_in_with,
        # Existing contract: an explicit `return None` carries a value node.
        explicit_return_none,
    ],
)
def test_returns_true(func):
    assert does_function_return_value(func) is True


def test_nested_function_defined_inside_a_function_is_dedented():
    def outer():
        def helper():
            return 1

        helper()

    assert does_function_return_value(outer) is False


@tool
def tool_without_annotation_with_nested_helper():
    """A tool without a return annotation that defines a nested helper."""

    def helper():
        return 1

    helper()


@tool
async def async_tool_without_annotation_with_nested_defs():
    """An async tool without a return annotation that defines nested helpers."""

    async def helper():
        return 1

    class Inner:
        def method(self):
            return 1

    await helper()
    Inner()


@pytest.mark.parametrize(
    "func",
    [
        tool_without_annotation_with_nested_helper,
        async_tool_without_annotation_with_nested_defs,
    ],
)
def test_tool_with_nested_return_registers_without_return_annotation(func):
    catalog = ToolCatalog()
    catalog.add_tool(func, "test_toolkit")
    assert len(catalog) == 1
