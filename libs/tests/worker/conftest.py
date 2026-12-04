from typing import Any

import pytest
from fastapi import FastAPI


@pytest.fixture(autouse=True)
def fastapi_without_native_request_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build every FastAPI app in these tests with FastAPI's native request logs off.

    FastAPI's native telemetry calls the OpenTelemetry logs API with positional
    arguments that opentelemetry-api 1.46 rejects, so every request to a default
    ``FastAPI()`` returns 500. The worker app from ``create_arcade_mcp`` turns those
    logs off the same way; these tests build their own apps for ``FastAPIWorker``.
    """
    original_init = FastAPI.__init__

    def init(self: FastAPI, *args: Any, telemetry: Any = None, **kwargs: Any) -> None:
        original_init(self, *args, telemetry={"logs": False, **(telemetry or {})}, **kwargs)

    monkeypatch.setattr(FastAPI, "__init__", init)
