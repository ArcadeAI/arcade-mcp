"""Keep the deployer's own uv and pip index config out of the deploy tests."""

import os

import pytest

_INDEX_VARIABLES = (
    "UV_INDEX",
    "UV_DEFAULT_INDEX",
    "UV_INDEX_URL",
    "UV_EXTRA_INDEX_URL",
    "UV_CONFIG_FILE",
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
)


@pytest.fixture(autouse=True)
def _no_author_index_config(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _INDEX_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("UV_NO_CONFIG", "1")
