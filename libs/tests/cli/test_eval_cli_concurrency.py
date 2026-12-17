from pathlib import Path

import pytest
from arcade_cli.main import cli
from typer.testing import CliRunner

pytestmark = pytest.mark.evals


@pytest.mark.parametrize("option", ["--max-concurrent", "-c"])
def test_evals_cli_rejects_zero_concurrency(tmp_path: Path, option: str) -> None:
    result = CliRunner().invoke(
        cli, ["evals", option, "0", "--api-key", "openai:test-key", str(tmp_path)]
    )

    assert result.exit_code == 2, result.output
    assert "range" in result.output
