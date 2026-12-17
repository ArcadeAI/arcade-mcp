import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from arcade_cli.main import cli
from arcade_evals.eval import EvaluationResult
from typer.testing import CliRunner

pytestmark = pytest.mark.evals


@pytest.mark.parametrize("output_format", ["json", "html"])
@pytest.mark.parametrize(("has_warning", "pass_rate"), [(False, 100), (True, 50)])
def test_evals_only_failed_preserves_pass_rate_when_no_cases_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output_format: str,
    has_warning: bool,
    pass_rate: int,
) -> None:
    eval_file = tmp_path / "eval_report.py"
    eval_file.write_text(
        "from arcade_evals import EvalSuite, tool_eval\n"
        "@tool_eval()\n"
        "def report():\n"
        "    return EvalSuite(name='Report', system_message='Test')\n",
        encoding="utf-8",
    )
    cases = [
        {
            "name": "Passing case",
            "evaluation": EvaluationResult(passed=True, score=1.0),
        }
    ]
    if has_warning:
        cases.append({
            "name": "Warning case",
            "evaluation": EvaluationResult(warning=True, score=0.5),
        })
    provider_result = {"model": "gpt-4o", "cases": cases}
    monkeypatch.setattr(
        "arcade_evals.eval._run_with_openai", AsyncMock(return_value=provider_result)
    )
    report_file = tmp_path / f"report.{output_format}"

    result = CliRunner().invoke(
        cli,
        [
            "evals",
            "--only-failed",
            "--api-key",
            "openai:test-key",
            "-o",
            str(report_file),
            str(eval_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Showing only 0 failed evaluation(s)" in result.output
    report = report_file.read_text(encoding="utf-8")
    if output_format == "json":
        summary = json.loads(report)["summary"]
        assert summary["total_cases"] == 0
        assert summary["original_counts"]["total"] == len(cases)
        assert summary["original_counts"]["passed"] == 1
        assert summary["pass_rate"] == pass_rate
    else:
        assert "Passing case" not in report
        assert "Warning case" not in report
        assert f"Pass Rate: <strong>{pass_rate:.1f}%</strong>" in report
