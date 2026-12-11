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
def _no_author_index_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    for name in _INDEX_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("UV_NO_CONFIG", raising=False)
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    # An empty user config directory hides the developer's own uv.toml. UV_NO_CONFIG would
    # also hide the test project's [tool.uv] indexes, as it does for uv itself.
    empty = tmp_path_factory.mktemp("user-config")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(empty))
    monkeypatch.setenv("APPDATA", str(empty))
