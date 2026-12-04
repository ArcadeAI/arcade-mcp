import logging
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from arcade_serve.fastapi import telemetry
from arcade_serve.fastapi.telemetry import OTELHandler, ShutdownError
from fastapi import FastAPI
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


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
def root_logger_handlers():
    root = logging.getLogger()
    saved_handlers = root.handlers.copy()
    saved_level = root.level
    for stale in _otel_log_handlers(root):
        root.removeHandler(stale)
    yield root
    root.handlers = saved_handlers
    root.setLevel(saved_level)


@pytest.fixture
def in_memory_exporters(monkeypatch):
    span_exporter = InMemorySpanExporter()
    log_exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda: span_exporter)
    monkeypatch.setattr(telemetry, "OTLPLogExporter", lambda: log_exporter)
    monkeypatch.setattr(
        telemetry, "OTLPMetricExporter", lambda: ConsoleMetricExporter(out=StringIO())
    )
    return span_exporter, log_exporter


@pytest.fixture
def uninstrument_clients():
    yield
    for instrumentor in (
        HTTPXClientInstrumentor(),
        AioHttpClientInstrumentor(),
        RequestsInstrumentor(),
        LoggingInstrumentor(),
    ):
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
            id="legacy-sdk-auto-instrumentation-enabled",
        ),
        pytest.param(
            {"OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED": "false"},
            id="legacy-sdk-auto-instrumentation-disabled",
        ),
        pytest.param(
            {"OTEL_PYTHON_LOG_AUTO_INSTRUMENTATION": "false"},
            id="logging-instrumentation-disabled",
        ),
    ],
)
def test_stdlib_logs_export_through_exactly_one_handler(
    env, monkeypatch, app, root_logger_handlers, in_memory_exporters, uninstrument_clients
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _, log_exporter = in_memory_exporters

    handler = OTELHandler(enable=True, log_level=logging.INFO)
    handler.instrument_app(app)
    try:
        assert len(_otel_log_handlers(root_logger_handlers)) == 1

        logging.getLogger("arcade.test").warning("exported through otel")
        assert handler._logger_provider is not None
        handler._logger_provider.force_flush()

        bodies = [log.log_record.body for log in log_exporter.get_finished_logs()]
        assert bodies.count("exported through otel") == 1
    finally:
        handler.shutdown()


def test_existing_otel_log_handler_is_not_duplicated(
    app, root_logger_handlers, in_memory_exporters, uninstrument_clients
):
    LoggingInstrumentor().instrument()
    assert len(_otel_log_handlers(root_logger_handlers)) == 1

    handler = OTELHandler(enable=True)
    handler.instrument_app(app)
    try:
        assert len(_otel_log_handlers(root_logger_handlers)) == 1
    finally:
        handler.shutdown()


def test_http_clients_are_instrumented_through_public_api(
    app, root_logger_handlers, in_memory_exporters, uninstrument_clients
):
    handler = OTELHandler(enable=True)
    handler.instrument_app(app)
    try:
        assert HTTPXClientInstrumentor().is_instrumented_by_opentelemetry
        assert AioHttpClientInstrumentor().is_instrumented_by_opentelemetry
        assert RequestsInstrumentor().is_instrumented_by_opentelemetry
    finally:
        handler.shutdown()


def test_shutdown_detaches_the_log_handler(
    app, root_logger_handlers, in_memory_exporters, uninstrument_clients
):
    handler = OTELHandler(enable=True)
    handler.instrument_app(app)
    handler.shutdown()

    assert _otel_log_handlers(root_logger_handlers) == []


def test_resource_uses_stable_semconv_attribute_names(
    monkeypatch, app, root_logger_handlers, in_memory_exporters, uninstrument_clients
):
    monkeypatch.setenv("ARCADE_ENVIRONMENT", "staging")
    handler = OTELHandler(enable=True, service_name="svc", service_version="1.2.3")
    handler.instrument_app(app)
    try:
        assert dict(handler.resource.attributes) == {
            "service.name": "svc",
            "service.version": "1.2.3",
            "deployment.environment.name": "staging",
        }
    finally:
        handler.shutdown()
