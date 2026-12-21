"""
Observability wiring — issue #50.

- JSON structured logging to stdout (so App Service / Log Analytics)
  with correlation fields already emitted.
- Optional Application Insights export through the Azure Monitor
  OpenTelemetry log exporter when APPLICATIONINSIGHTS_CONNECTION_STRING
  (additive appsettings) is set. The connection string names the ingestion
  target only; it is not a secret, so deploy.yml re-applies it on every
  deploy (2026-09-13).

Both the API (api/main.py) and the WebJobs (api/jobs.py, imported by every
App_Data/jobs/*/run.py) call configure_logging() once at import, so the
worker and triggered jobs export to the same Application Insights resource
as the web process. The call is idempotent: the export owns a background
batch thread, and configuring twice would leave an orphaned one behind.

Logs only, on purpose. App Service Linux auto-instrumentation
(ApplicationInsightsAgent_EXTENSION_VERSION=~3) already reports requests
and dependencies for the web process. configure_azure_monitor() from the
azure-monitor-opentelemetry distro would instrument FastAPI, requests and
urllib3 a second time and try to replace the agent's global providers, so
this module uses azure-monitor-opentelemetry-exporter with a private
LoggerProvider and touches no OpenTelemetry globals.

What Application Insights receives (docs/architecture.md, "Observability"):

- every record at or above FLUX_APPINSIGHTS_LOG_LEVEL (default INFO) as a
  trace, with traceId, logger and the JSON correlation fields (plus any other
  extra={...} fields) as customDimensions. operation_Id is the active
  OpenTelemetry trace (the agent's request span in the web process), so
  records join the request telemetry the agent sends;
- records logged with exc_info (the global 500 handler in api/main.py,
  logger.exception(...) anywhere) as exception telemetry with the stack.
  That covers unhandled request failures without a second exporter.

What it never receives: the exporter's and OpenTelemetry's own loggers, or
anything logged on an OpenTelemetry export thread (a transport warning would
otherwise be re-queued through the pipeline that failed to send it), and
uvicorn's per-request access lines, which stay on stdout only.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

_trace_id: ContextVar[str | None] = ContextVar("_flux_trace_id", default=None)

# Correlation fields that callers attach with extra={...}; emitted in the JSON
# stdout record and as Application Insights customDimensions.
CORRELATION_KEYS: tuple[str, ...] = (
    "subscriptionId",
    "costType",
    "window",
    "qpuEstimated",
    "qpuConsumed",
    "qpuRemaining",
    "retryAfter",
    "runId",
    "scopeId",
    "statusCode",
)

# Loggers whose INFO output is per-call chatter rather than Flux signal. The
# Azure SDK's http_logging_policy logs the request and response headers of
# every ARG, Cost Management and Blob call; azure.identity logs each token
# acquisition; urllib3 logs every connection at DEBUG; azure.monitor and
# opentelemetry are the exporter itself. Raising them to WARNING keeps stdout
# readable and stops the Application Insights export from carrying thousands
# of header dumps a day.
NOISY_LOGGER_LEVELS: dict[str, int] = {
    "azure.core.pipeline.policies.http_logging_policy": logging.WARNING,
    "azure.identity": logging.WARNING,
    "urllib3": logging.WARNING,
    "azure.monitor.opentelemetry": logging.WARNING,
    "opentelemetry": logging.WARNING,
}

# Records that must not reach Application Insights whatever their level: the
# exporter's own loggers (feedback loop when ingestion is unreachable or the
# queue is full) and uvicorn's access log (one line per request, already on
# stdout; App Service request logs cover it).
APP_INSIGHTS_EXCLUDED_LOGGERS: tuple[str, ...] = ("azure.monitor.opentelemetry", "opentelemetry", "uvicorn.access")

# OpenTelemetry names its batch and periodic export threads Otel*. Anything
# logged there (an azure.core retry warning while posting a batch, statsbeat)
# is the export talking about itself and would feed back into the queue.
_EXPORT_THREAD_PREFIX = "Otel"

# Attribute value types OpenTelemetry accepts; anything else is stringified
# rather than dropped with an SDK warning.
_ATTRIBUTE_TYPES = (str, bool, int, float)
_STANDARD_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime", "taskName"}

_configured = False


def current_trace_id() -> str | None:
    return _trace_id.get()


def new_trace_id() -> str:
    value = uuid.uuid4().hex[:16]
    _trace_id.set(value)
    return value


def set_trace_id(value: str):
    return _trace_id.set(value)


def reset_trace_id(token) -> None:
    _trace_id.reset(token)


class FluxJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:  # type: ignore[override]
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "traceId": getattr(record, "traceId", None) or current_trace_id(),
        }
        for key in CORRELATION_KEYS:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = self.formatException(record.exc_info)
        # Drop None keys to keep payload small.
        return json.dumps({k: v for k, v in payload.items() if v is not None}, ensure_ascii=False)


class AppInsightsRecordFilter(logging.Filter):
    """Shape a record for the OpenTelemetry handler and drop the ones that must stay local.

    OpenTelemetry's LoggingHandler turns every non-standard record attribute
    (whatever the caller passed in ``extra={...}``) into a log attribute, and
    the Azure Monitor exporter writes log attributes as customDimensions. So the
    request trace id and the logger name are set as attributes here, and any
    value OpenTelemetry cannot carry is stringified. The stdout formatter is
    unaffected: it runs first and reads only its own fields.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # type: ignore[override]
        for excluded in APP_INSIGHTS_EXCLUDED_LOGGERS:
            if record.name == excluded or record.name.startswith(excluded + "."):
                return False
        if (record.threadName or "").startswith(_EXPORT_THREAD_PREFIX):
            return False
        trace = getattr(record, "traceId", None) or current_trace_id()
        if trace:
            record.traceId = trace
        record.logger = record.name
        for key, value in list(vars(record).items()):
            if key in _STANDARD_RECORD_ATTRS or value is None or isinstance(value, _ATTRIBUTE_TYPES):
                continue
            if isinstance(value, (list, tuple)) and all(isinstance(item, _ATTRIBUTE_TYPES) for item in value):
                continue
            setattr(record, key, str(value))
        return True


def _application_insights_handler(connection_string: str, exporter: Any = None) -> logging.Handler:
    """Build a logging handler that ships records to Application Insights.

    A private LoggerProvider with a batch processor in front of
    AzureMonitorLogExporter. Nothing global is set, so the App Service agent's
    tracer, meter and logger providers stay as they are. ``exporter`` replaces
    the Azure Monitor exporter in tests.

    Non-blocking by construction: emit() enqueues (8192 records; a full queue
    drops records with a warning instead of blocking) and a daemon thread posts batches every 5 s with a 10 s
    network timeout, so a slow or dead ingestion endpoint cannot stall a
    request or a job. Failed batches are retried from local temp storage. The
    provider flushes at interpreter exit.
    """
    import warnings

    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource

    if exporter is None:
        from azure.monitor.opentelemetry.exporter import AzureMonitorLogExporter

        exporter = AzureMonitorLogExporter(connection_string=connection_string, timeout=10.0)
    attributes: dict[str, str] = {}
    if not os.getenv("OTEL_SERVICE_NAME"):
        # cloud_RoleName: the site name in App Service (web and WebJobs alike).
        attributes["service.name"] = os.getenv("WEBSITE_SITE_NAME") or "flux"
    provider = LoggerProvider(resource=Resource.create(attributes))
    provider.add_log_record_processor(
        BatchLogRecordProcessor(exporter, max_queue_size=8192, schedule_delay_millis=5000, export_timeout_millis=10000)
    )
    with warnings.catch_warnings():
        # opentelemetry-sdk 1.44 deprecates its LoggingHandler in favour of
        # opentelemetry-instrumentation-logging. The SDK class is kept: it has
        # the same API in the agent's older SDK, which can shadow ours on
        # App Service, and it needs no extra package.
        warnings.simplefilter("ignore", DeprecationWarning)
        handler = LoggingHandler(logger_provider=provider)
    handler.logger_provider = provider  # type: ignore[attr-defined]
    return handler


def _attach_application_insights(root: logging.Logger, connection_string: str) -> logging.Handler | None:
    logger = logging.getLogger("flux.observability")
    level_name = os.getenv("FLUX_APPINSIGHTS_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    try:
        handler = _application_insights_handler(connection_string)
    except Exception as exc:  # optional path: a missing package or a bad connection string must not stop the app
        logger.warning("Application Insights handler not attached: %s", exc)
        return None
    handler.setLevel(level)
    handler.addFilter(AppInsightsRecordFilter())
    # The message stays the message; the JSON fields travel as customDimensions,
    # so Kusto queries filter on customDimensions.traceId instead of parsing a
    # JSON blob out of the message column.
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    logger.info("Application Insights export enabled at %s", logging.getLevelName(level))
    return handler


def configure_logging(force: bool = False) -> None:
    """Install the JSON stdout handler and, when configured, the App Insights export.

    Idempotent: the second and later calls are no-ops unless ``force`` is set
    (tests). api/main.py and api/jobs.py both call it at import, and a WebJob
    that imports api.jobs must not end up with two exporter threads.
    """
    global _configured
    if _configured and not force:
        return
    level_name = os.getenv("FLUX_LOG_LEVEL", os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    handler = logging.StreamHandler()
    handler.setFormatter(FluxJsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name, noisy_level in NOISY_LOGGER_LEVELS.items():
        logging.getLogger(name).setLevel(noisy_level)
    # Attach Application Insights handler if a connection string is present.
    # Additive appsettings (never GET->PUT wipe).
    conn = os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "").strip()
    if conn:
        _attach_application_insights(root, conn)
    _configured = True


def log_with_context(logger: logging.Logger, level: int, msg: str, *args: Any, extra: dict[str, Any] | None = None, exc_info: Any = None) -> None:
    base: dict[str, Any] = {"traceId": current_trace_id()}
    if extra:
        base.update(extra)
    logger.log(level, msg, *args, extra=base, exc_info=exc_info)
