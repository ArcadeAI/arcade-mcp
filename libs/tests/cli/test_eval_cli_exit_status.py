from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from arcade_cli.main import cli
from arcade_evals import CapturedCase, CaptureResult
from arcade_evals.eval import EvaluationResult
from typer.testing import CliRunner

pytestmark = pytest.mark.evals


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("partial_success", [False, True])
def test_evals_exit_status_distinguishes_total_and_partial_provider_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture: bool, partial_success: bool
) -> None:
    eval_file = tmp_path / "eval_search.py"
    eval_file.write_text(
        "from arcade_evals import EvalSuite, tool_eval\n"
        "@tool_eval()\n"
        "def search():\n"
        "    return EvalSuite(name='Search', system_message='Find matching results.')\n",
        encoding="utf-8",
    )

    async def run_provider(_suite, _api_key, model: str, **_kwargs):
        if not partial_success or model == "gpt-4o-mini":
            raise ConnectionError("Provider unavailable")
        if capture:
            return CaptureResult(
                suite_name="Search",
                provider="openai",
                model=model,
                captured_cases=[CapturedCase(case_name="Search", user_message="Find results.")],
            )
        return {
            "model": model,
            "suite_name": "Search",
            "cases": [
                {
                    "name": "Search",
                    "input": "Find results.",
                    "evaluation": EvaluationResult(score=1.0, passed=True),
                }
            ],
        }

    adapter = "_capture_with_openai" if capture else "_run_with_openai"
    provider = AsyncMock(side_effect=run_provider)
    monkeypatch.setattr(f"arcade_evals.eval.{adapter}", provider)
    report_file = tmp_path / "report.json"
    arguments = [
        "evals",
        "--use-provider",
        "openai:gpt-4o,gpt-4o-mini",
        "--api-key",
        "openai:test-key",
        "-o",
        str(report_file),
        str(eval_file),
    ]
    if capture:
        arguments.append("--capture")

    result = CliRunner().invoke(cli, arguments)

    assert provider.await_count == 2
    assert "Provider unavailable" in result.output
    if partial_success:
        assert result.exit_code == 0, result.output
        assert "1 succeeded, 1 failed" in result.output
        assert report_file.is_file()
    else:
        operation = "captures" if capture else "evaluations"
        assert f"No {operation} completed successfully" in result.output
        assert result.exit_code == 1, result.output
        assert not report_file.exists()
