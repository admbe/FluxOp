"""api/observability.py: JSON stdout records and the Application Insights export.

The Application Insights handler is the real OpenTelemetry LoggingHandler and
batch processor, with an in-memory exporter in place of AzureMonitorLogExporter,
so the test never opens a network connection. The captured records are then run
through the Azure Monitor exporter's own envelope conversion to check what lands
in customDimensions and the exceptions table.
"""
from __future__ import annotations

import json
import logging
import unittest
from unittest.mock import patch

from opentelemetry.sdk._logs import export as _otel_log_export

from api import observability

# Newer opentelemetry-sdk releases name it InMemoryLogRecordExporter; the old name warns.
InMemoryLogExporter = getattr(_otel_log_export, "InMemoryLogRecordExporter", None) or _otel_log_export.InMemoryLogExporter


class _Capture:
    """Stands in for _application_insights_handler with an in-memory exporter."""

    def __init__(self) -> None:
        self.exporters: list[InMemoryLogExporter] = []
        self.handlers: list[logging.Handler] = []
        self.connection_strings: list[str] = []

    def __call__(self, connection_string: str) -> logging.Handler:
        exporter = InMemoryLogExporter()
        handler = _REAL_FACTORY(connection_string, exporter=exporter)
        self.connection_strings.append(connection_string)
        self.exporters.append(exporter)
        self.handlers.append(handler)
        return handler

    def records(self, index: int = 0) -> list:
        self.handlers[index].logger_provider.force_flush()  # type: ignore[attr-defined]
        return [data.log_record for data in self.exporters[index].get_finished_logs()]

    def clear(self, index: int = 0) -> None:
        self.handlers[index].logger_provider.force_flush()  # type: ignore[attr-defined]
        self.exporters[index].clear()

    def shutdown(self) -> None:
        for handler in self.handlers:
            handler.logger_provider.shutdown()  # type: ignore[attr-defined]


# The real factory, kept before any test patches the module attribute.
_REAL_FACTORY = observability._application_insights_handler


def _envelope(log_data):
    from azure.monitor.opentelemetry.exporter.export.logs._exporter import _convert_log_to_envelope

    return _convert_log_to_envelope(log_data)


CONNECTION = "InstrumentationKey=00000000-0000-0000-0000-000000000000;IngestionEndpoint=https://example.invalid/"


class ObservabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        root = logging.getLogger()
        self._saved_handlers = list(root.handlers)
        self._saved_level = root.level
        self._saved_noisy = {name: logging.getLogger(name).level for name in observability.NOISY_LOGGER_LEVELS}
        self._saved_configured = observability._configured
        self.capture = _Capture()

    def tearDown(self) -> None:
        self.capture.shutdown()
        root = logging.getLogger()
        root.handlers = self._saved_handlers
        root.setLevel(self._saved_level)
        for name, level in self._saved_noisy.items():
            logging.getLogger(name).setLevel(level)
        observability._configured = self._saved_configured

    def _configure(self, env: dict[str, str]) -> None:
        with patch.dict("os.environ", env), patch.object(observability, "_application_insights_handler", self.capture):
            observability.configure_logging(force=True)

    def test_without_connection_string_only_stdout_json_is_installed(self) -> None:
        with patch.dict("os.environ", {"APPLICATIONINSIGHTS_CONNECTION_STRING": ""}):
            observability.configure_logging(force=True)
        root = logging.getLogger()
        self.assertEqual(len(root.handlers), 1)
        self.assertIsInstance(root.handlers[0].formatter, observability.FluxJsonFormatter)
        for name, level in observability.NOISY_LOGGER_LEVELS.items():
            self.assertEqual(logging.getLogger(name).level, level)

    def test_configure_logging_is_idempotent(self) -> None:
        with patch.dict("os.environ", {"APPLICATIONINSIGHTS_CONNECTION_STRING": CONNECTION}), patch.object(
            observability, "_application_insights_handler", self.capture
        ):
            observability.configure_logging(force=True)
            observability.configure_logging()
            observability.configure_logging()
        self.assertEqual(len(self.capture.handlers), 1)
        root = logging.getLogger()
        self.assertEqual(sum(h is self.capture.handlers[0] for h in root.handlers), 1)
        self.assertEqual(len(root.handlers), 2)

    def test_application_insights_handler_carries_trace_id_and_correlation_fields(self) -> None:
        self._configure({"APPLICATIONINSIGHTS_CONNECTION_STRING": CONNECTION, "FLUX_APPINSIGHTS_LOG_LEVEL": "WARNING"})
        handler = self.capture.handlers[0]
        self.capture.clear()  # drop the 'export enabled' line configure_logging itself logs
        self.assertEqual(self.capture.connection_strings, [CONNECTION])
        self.assertEqual(handler.level, logging.WARNING)
        self.assertEqual(handler.formatter._fmt, "%(message)s")  # type: ignore[union-attr]

        token = observability.set_trace_id("abc123")
        try:
            observability.log_with_context(
                logging.getLogger("flux.cost"), logging.WARNING, "throttled", extra={"subscriptionId": "sub-1", "retryAfter": 20}
            )
            logging.getLogger("flux.cost").info("below the handler level")
        finally:
            observability.reset_trace_id(token)

        records = self.capture.records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.body, "throttled")
        self.assertEqual(record.attributes["traceId"], "abc123")
        self.assertEqual(record.attributes["subscriptionId"], "sub-1")
        self.assertEqual(record.attributes["retryAfter"], 20)
        self.assertEqual(record.attributes["logger"], "flux.cost")

        envelope = _envelope(self.capture.exporters[0].get_finished_logs()[0])
        self.assertEqual(envelope.data.base_type, "MessageData")
        self.assertEqual(envelope.data.base_data.message, "throttled")
        properties = envelope.data.base_data.properties
        self.assertEqual(properties["traceId"], "abc123")
        self.assertEqual(properties["subscriptionId"], "sub-1")
        self.assertEqual(properties["logger"], "flux.cost")

    def test_trace_id_is_attached_from_the_context_when_not_passed(self) -> None:
        self._configure({"APPLICATIONINSIGHTS_CONNECTION_STRING": CONNECTION})
        self.capture.clear()
        token = observability.set_trace_id("ctx-7")
        try:
            logging.getLogger("flux.api").warning("plain call", extra={"payload": {"a": 1}})
        finally:
            observability.reset_trace_id(token)
        record = self.capture.records()[0]
        self.assertEqual(record.attributes["traceId"], "ctx-7")
        # A value OpenTelemetry cannot carry is stringified, not dropped.
        self.assertEqual(record.attributes["payload"], "{'a': 1}")

    def test_exporter_and_access_log_records_never_reach_application_insights(self) -> None:
        self._configure({"APPLICATIONINSIGHTS_CONNECTION_STRING": CONNECTION})
        self.capture.clear()  # drop the 'export enabled' line configure_logging itself logs
        logging.getLogger("azure.monitor.opentelemetry.exporter.export._base").error("Transient error")
        logging.getLogger("opentelemetry.sdk._shared_internal").error("Queue full, dropping log.")
        logging.getLogger("uvicorn.access").info("GET /api/health 200")
        logging.getLogger("flux.api").error("kept")
        self.assertEqual([r.body for r in self.capture.records()], ["kept"])

    def test_records_logged_on_an_export_thread_are_dropped(self) -> None:
        self._configure({"APPLICATIONINSIGHTS_CONNECTION_STRING": CONNECTION})
        self.capture.clear()
        import threading

        thread = threading.Thread(
            target=lambda: logging.getLogger("azure.core.pipeline.policies._retry").warning("retrying"),
            name="OtelBatchLogRecordProcessor",
        )
        thread.start()
        thread.join()
        logging.getLogger("azure.core.pipeline.policies._retry").warning("from a request")
        self.assertEqual([r.body for r in self.capture.records()], ["from a request"])

    def test_exception_records_become_exception_telemetry(self) -> None:
        self._configure({"APPLICATIONINSIGHTS_CONNECTION_STRING": CONNECTION})
        self.capture.clear()  # drop the 'export enabled' line configure_logging itself logs
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            logging.getLogger("flux.api").exception("Unhandled exception at GET /api/x")
        self.capture.records()  # flush the batch processor
        finished = self.capture.exporters[0].get_finished_logs()
        self.assertEqual(len(finished), 1)
        attributes = finished[0].log_record.attributes
        self.assertEqual(attributes["exception.type"], "RuntimeError")
        self.assertIn("RuntimeError: boom", attributes["exception.stacktrace"])
        envelope = _envelope(finished[0])
        self.assertEqual(envelope.data.base_type, "ExceptionData")
        self.assertEqual(envelope.data.base_data.exceptions[0].type_name, "RuntimeError")

    def test_handler_failure_fails_open(self) -> None:
        def broken(_connection_string: str) -> logging.Handler:
            raise ValueError("Invalid instrumentation key")

        with patch.dict("os.environ", {"APPLICATIONINSIGHTS_CONNECTION_STRING": "garbage"}), patch.object(
            observability, "_application_insights_handler", broken
        ):
            observability.configure_logging(force=True)
        root = logging.getLogger()
        self.assertEqual(len(root.handlers), 1)
        self.assertIsInstance(root.handlers[0].formatter, observability.FluxJsonFormatter)

    def test_real_exporter_is_built_from_the_connection_string(self) -> None:
        # Statsbeat off so building the exporter starts no SDK-usage reporting thread. The
        # exporter also parses APPLICATIONINSIGHTS_CONNECTION_STRING from the environment
        # (an empty value raises), so pin it the way configure_logging() sees it in prod.
        env = {"APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL": "true", "APPLICATIONINSIGHTS_CONNECTION_STRING": CONNECTION}
        with patch.dict("os.environ", env):
            handler = observability._application_insights_handler(CONNECTION)
        try:
            processor = handler.logger_provider._multi_log_record_processor._log_record_processors[0]  # type: ignore[attr-defined]
            exporter = processor._batch_processor._exporter
            self.assertEqual(type(exporter).__name__, "AzureMonitorLogExporter")
            self.assertEqual(exporter._instrumentation_key, "00000000-0000-0000-0000-000000000000")
        finally:
            handler.logger_provider.shutdown()  # type: ignore[attr-defined]

    def test_json_formatter_emits_trace_id_and_correlation_fields(self) -> None:
        formatter = observability.FluxJsonFormatter()
        token = observability.set_trace_id("trace-9")
        try:
            record = logging.LogRecord("flux.focus", logging.INFO, __file__, 1, "imported %d rows", (3,), None)
            record.runId = "run-1"
            payload = json.loads(formatter.format(record))
        finally:
            observability.reset_trace_id(token)
        self.assertEqual(payload["message"], "imported 3 rows")
        self.assertEqual(payload["traceId"], "trace-9")
        self.assertEqual(payload["runId"], "run-1")
        self.assertEqual(payload["logger"], "flux.focus")
        self.assertNotIn("exception", payload)


if __name__ == "__main__":
    unittest.main()
