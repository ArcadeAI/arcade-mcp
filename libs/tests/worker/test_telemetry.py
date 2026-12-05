import importlib.util
import logging
import subprocess
import sys
import textwrap
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from arcade_serve.fastapi import telemetry
from arcade_serve.fastapi.telemetry import OTELHandler, ShutdownError
from fastapi import FastAPI
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.util._once import Once

# opentelemetry 1.46 made the logs modules public and deprecated the underscore paths.
try:
    from opentelemetry import logs as api_logs
    from opentelemetry.sdk import logs as sdk_logs
    from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
except ImportError:
    from opentelemetry import _logs as api_logs  # type: ignore[no-redef]
    from opentelemetry.sdk import _logs as sdk_logs  # type: ignore[no-redef]
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter

set_logger_provider = api_logs.set_logger_provider
LoggerProvider = sdk_logs.LoggerProvider


@pytest.fixture
def app():
    return FastAPI()


@pytest.fixture
def handler_disabled(app):
    return OTELHandler(enable=False)


@patch("arcade_serve.fastapi.telemetry.logging")
@patch("arcade_serve.fastapi.telemetry.FastAPIInstrumentor")
@patch("arcade_serve.fastapi.telemetry.OTLPLogExporter")
@patch("arcade_serve.fastapi.telemetry.OTLPMetricExporter")
@patch("arcade_serve.fastapi.telemetry.OTLPSpanExporter")
def test_init_with_enable_true(
    mock_span_exporter,
    mock_metric_exporter,
    mock_log_exporter,
    mock_instrumentor,
    mock_logging,
    app,
):
    # Mock the methods that may cause network calls
    mock_span_exporter.return_value.shutdown = MagicMock()
    mock_metric_exporter.return_value.shutdown = MagicMock()
    mock_log_exporter.return_value.shutdown = MagicMock()

    # Initialize OTELHandler within the scope of the mocks
    handler = OTELHandler(enable=True)
    handler.instrument_app(app)

    # Verify that the resource is set correctly
    assert handler.resource.attributes["service.name"] == "worker"
    assert "deployment.environment.name" in handler.resource.attributes

    # Verify that initialization methods are called
    assert handler._tracer_provider is not None
    assert handler._tracer_span_exporter is not None
    assert handler._meter_provider is not None
    assert handler._meter_reader is not None
    assert handler._logger_provider is not None
    assert handler._log_processor is not None

    # Verify that FastAPIInstrumentor is used
    mock_instrumentor.return_value.instrument_app.assert_called_once_with(
        app, excluded_urls="/worker/health", exclude_spans=["send", "receive"]
    )


@patch("arcade_serve.fastapi.telemetry.logging")
@patch("arcade_serve.fastapi.telemetry.FastAPIInstrumentor")
def test_init_with_enable_false(mock_instrumentor, mock_logging, app):
    handler = OTELHandler(enable=False)
    handler.instrument_app(app)

    # Verify that resources are not initialized
    assert handler._tracer_provider is None
    assert handler._tracer_span_exporter is None
    assert handler._meter_provider is None
    assert handler._meter_reader is None
    assert handler._logger_provider is None
    assert handler._log_processor is None

    # Verify that FastAPIInstrumentor is not called
    mock_instrumentor.return_value.instrument_app.assert_not_called()


@patch("arcade_serve.fastapi.telemetry.OTLPLogExporter")
@patch("arcade_serve.fastapi.telemetry.OTLPMetricExporter")
@patch("arcade_serve.fastapi.telemetry.OTLPSpanExporter")
def test_shutdown(mock_span_exporter, mock_metric_exporter, mock_log_exporter, app):
    # Mock the shutdown methods
    mock_span_exporter.return_value.shutdown = MagicMock()
    mock_metric_exporter.return_value.shutdown = MagicMock()
    mock_log_exporter.return_value.shutdown = MagicMock()

    handler = OTELHandler(enable=True)
    handler.instrument_app(app)

    # Call shutdown method
    handler.shutdown()

    # Verify that shutdown methods are called
    mock_span_exporter.return_value.shutdown.assert_called_once()
    mock_metric_exporter.return_value.shutdown.assert_called_once()
    mock_log_exporter.return_value.shutdown.assert_called_once()


def test_shutdown_tracer_not_initialized(handler_disabled):
    with pytest.raises(ShutdownError) as exc_info:
        handler_disabled._shutdown_tracer()
    assert "Tracer provider not initialized" in str(exc_info.value)


def test_shutdown_metrics_not_initialized(handler_disabled):
    with pytest.raises(ShutdownError) as exc_info:
        handler_disabled._shutdown_metrics()
    assert "Meter provider not initialized" in str(exc_info.value)


def test_shutdown_logging_not_initialized(handler_disabled):
    with pytest.raises(ShutdownError) as exc_info:
        handler_disabled._shutdown_logging()
    assert "Log provider not initialized" in str(exc_info.value)


@patch("arcade_serve.fastapi.telemetry.get_meter_provider")
@patch("arcade_serve.fastapi.telemetry.OTLPLogExporter")
@patch("arcade_serve.fastapi.telemetry.OTLPMetricExporter")
@patch("arcade_serve.fastapi.telemetry.OTLPSpanExporter")
def test_get_meter(
    mock_span_exporter, mock_metric_exporter, mock_log_exporter, mock_get_meter_provider, app
):
    # Mock the methods that may cause network calls
    mock_span_exporter.return_value.shutdown = MagicMock()
    mock_metric_exporter.return_value.shutdown = MagicMock()
    mock_log_exporter.return_value.shutdown = MagicMock()

    handler = OTELHandler(enable=True)
    handler.instrument_app(app)

    # Call get_meter method
    handler.get_meter()

    # Verify that get_meter_provider is called
    mock_get_meter_provider.assert_called_once()


@pytest.fixture
def root_logger():
    root = logging.getLogger()
    saved_handlers = root.handlers.copy()
    saved_level = root.level
    for stale in _otel_log_handlers(root):
        root.removeHandler(stale)
    yield root
    root.handlers = saved_handlers
    root.setLevel(saved_level)


@pytest.fixture
def unset_global_logger_provider(monkeypatch):
    """Let each test install its own global logger provider, which OTel sets only once.

    The logs API's internal module moved in opentelemetry-api 1.46; the function's
    globals are that module's namespace in every version.
    """
    logs_state = set_logger_provider.__globals__
    monkeypatch.setitem(logs_state, "_LOGGER_PROVIDER", None)
    monkeypatch.setitem(logs_state, "_LOGGER_PROVIDER_SET_ONCE", Once())


@pytest.fixture
def log_exporter(monkeypatch, unset_global_logger_provider):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(telemetry, "OTLPLogExporter", lambda: exporter)
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", InMemorySpanExporter)
    monkeypatch.setattr(
        telemetry, "OTLPMetricExporter", lambda: ConsoleMetricExporter(out=StringIO())
    )
    monkeypatch.setattr(telemetry, "HTTPXClientInstrumentor", MagicMock())
    monkeypatch.setattr(telemetry, "AioHttpClientInstrumentor", MagicMock())
    monkeypatch.setattr(telemetry, "RequestsInstrumentor", MagicMock())
    return exporter


@pytest.fixture
def uninstrument_logging():
    yield
    instrumentor = LoggingInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()


def _otel_log_handlers(root: logging.Logger) -> list[logging.Handler]:
    return [h for h in root.handlers if isinstance(h, LoggingHandler)]


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="no-otel-logging-env"),
        pytest.param(
            {"OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED": "true"},
            id="sdk-auto-instrumentation-enabled",
        ),
        pytest.param(
            {"OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED": "false"},
            id="sdk-auto-instrumentation-disabled",
        ),
    ],
)
def test_stdlib_logs_export_through_exactly_one_handler(
    env, monkeypatch, app, root_logger, log_exporter
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    handler = OTELHandler(enable=True, log_level=logging.INFO)
    handler.instrument_app(app)
    try:
        assert len(_otel_log_handlers(root_logger)) == 1

        logging.getLogger("arcade.test").warning("exported through otel")
        assert handler._logger_provider is not None
        handler._logger_provider.force_flush()

        bodies = [log.log_record.body for log in log_exporter.get_finished_logs()]
        assert bodies.count("exported through otel") == 1
    finally:
        handler.shutdown()


def test_exported_logs_carry_their_source_location(app, root_logger, log_exporter):
    handler = OTELHandler(enable=True, log_level=logging.INFO)
    handler.instrument_app(app)
    try:
        logging.getLogger("arcade.test").warning("located log")
        expected_line = sys._getframe().f_lineno - 1
        assert handler._logger_provider is not None
        handler._logger_provider.force_flush()

        [record] = [
            log.log_record
            for log in log_exporter.get_finished_logs()
            if log.log_record.body == "located log"
        ]
        assert record.attributes is not None
        assert record.attributes["code.file.path"] == __file__
        assert (
            record.attributes["code.function.name"]
            == "test_exported_logs_carry_their_source_location"
        )
        assert record.attributes["code.line.number"] == expected_line
    finally:
        handler.shutdown()


def test_existing_otel_log_handler_is_not_duplicated(
    app, root_logger, log_exporter, uninstrument_logging
):
    LoggingInstrumentor().instrument()
    assert len(_otel_log_handlers(root_logger)) == 1

    handler = OTELHandler(enable=True)
    handler.instrument_app(app)
    try:
        assert len(_otel_log_handlers(root_logger)) == 1

        logging.getLogger("arcade.test").warning("exported once")
        assert handler._logger_provider is not None
        handler._logger_provider.force_flush()

        bodies = [log.log_record.body for log in log_exporter.get_finished_logs()]
        assert bodies.count("exported once") == 1
    finally:
        handler.shutdown()


@pytest.mark.skipif(
    not hasattr(sdk_logs, "LoggingHandler"),
    reason="this opentelemetry-sdk no longer ships its own LoggingHandler",
)
def test_existing_sdk_log_handler_is_not_duplicated(monkeypatch, app, root_logger, log_exporter):
    # opentelemetry-instrument attaches the SDK's own handler to the root logger when
    # this variable is set, before the app builds its telemetry.
    monkeypatch.setenv("OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED", "true")
    auto_provider = LoggerProvider()
    sdk_handler = sdk_logs.LoggingHandler(logger_provider=auto_provider)
    root_logger.addHandler(sdk_handler)

    handler = OTELHandler(enable=True)
    handler.instrument_app(app)
    try:
        assert sdk_handler in root_logger.handlers
        assert _otel_log_handlers(root_logger) == []
    finally:
        handler.shutdown()
        auto_provider.shutdown()


def test_shutdown_detaches_the_log_handler(app, root_logger, log_exporter):
    handler = OTELHandler(enable=True)
    handler.instrument_app(app)
    handler.shutdown()

    assert _otel_log_handlers(root_logger) == []


@pytest.mark.skipif(
    importlib.util.find_spec("opentelemetry.logs") is None,
    reason="this opentelemetry-api predates the public logs modules",
)
def test_import_does_not_use_deprecated_logs_modules():
    # Deprecated modules warn once, on first import, so the check needs a fresh interpreter.
    script = textwrap.dedent(
        """
        import warnings

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            from arcade_serve.fastapi import telemetry

        for warning in caught:
            if warning.filename == telemetry.__file__:
                print(f"{warning.filename}:{warning.lineno}: {warning.message}")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout == ""
