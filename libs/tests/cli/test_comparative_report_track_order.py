from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_cli.formatters import TextFormatter
from arcade_evals import EvalSuite

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
async def test_comparative_report_uses_first_configured_track_as_baseline() -> None:
    suite = EvalSuite(name="Search", system_message="Find matching places.")
    tools = [{"name": "Search", "inputSchema": {"type": "object", "properties": {}}}]
    for track in ("candidate", "rollout", "baseline"):
        suite.add_tool_definitions(tools, track=track)
    first = suite.add_comparative_case("Cities", "Find Paris.")
    first.for_track("baseline", expected_tool_calls=[])
    first.for_track("candidate", expected_tool_calls=[])
    second = suite.add_comparative_case("Countries", "Find France.")
    second.for_track("candidate", expected_tool_calls=[])
    second.for_track("baseline", expected_tool_calls=[])
    second.for_track("rollout", expected_tool_calls=[])
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[]))])
    client = AsyncMock()
    client.chat.completions.create.return_value = response

    results = await suite.run_comparative(client, "gpt-4o")
    report = TextFormatter().format([list(results.values())])

    assert list(results) == ["baseline", "candidate", "rollout"]
    assert "Tracks: baseline vs candidate vs rollout" in report
    baseline_rows = [line for line in report.splitlines() if "(baseline)" in line]
    assert len(baseline_rows) == 2
    assert all(row.split("│")[1].strip() == "baseline" for row in baseline_rows)
