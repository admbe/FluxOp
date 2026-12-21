# NOTE: no `from __future__ import annotations` here, deliberately. Route
# functions wrapped by slowapi's @limiter.limit are introspected by FastAPI
# through the wrapper, whose __globals__ are slowapi's — postponed (string)
# annotations then fail to resolve for any name slowapi does not import, and
# FastAPI silently demotes the parameter to a required *query* param. That
# shipped POST /api/semantic/query rejecting every body with
# "query.payload: Field required" (Gitea #30 regression class). Eager
# annotations bind the real classes at def time, which is namespace-proof.
from contextlib import asynccontextmanager
import csv
from datetime import date, datetime, timezone
from io import StringIO
import json
import logging
import os
import re
from threading import Event, Thread
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from .auth import AuthService, require_admin, require_reader, session_from_request
from . import extensions
from .config import settings
from .database import DatabaseBusyError, FluxDatabase, SnapshotUnavailableError
from .disk_tiering_api import build_router as build_disk_tiering_router
from .evidence import anomaly_evidence, evidence_markdown, opportunity_evidence
from .intelligence_assistant import (
    TOOL_DEFINITIONS,
    WRITE_TOOL_NAMES,
    IntelligenceAssistant,
    IntelligenceBudgetExceeded,
    IntelligenceProviderError,
    IntelligenceUnavailable,
)
from .intelligence_export import IntelligenceExportRequest
from .models import (
    AiIntelligenceConfigUpdate,
    AllocationConfigUpdate,
    AzureIntegrationUpdate,
    BudgetGroupsUpdate,
    BudgetTargetsUpdate,
    CommitmentOptimizerOverride,
    CommitmentOptimizerRunRequest,
    CommitmentRecommendationDecision,
    OpportunityLifecycleUpdate,
    CostAnomalyReviewUpdate,
    ClientErrorReport,
    FiscalOutlookConfigUpdate,
    PlanningAssumptionsUpdate,
    GovernedReportRequest,
    ExpertExplorerRequest,
    SemanticQueryRequest,
    SemanticSqlExportRequest,
    SemanticSqlRequest,
    IntelligenceChatRequest,
    IntelligenceClientPerformance,
    IntelligenceFeedback,
    JobRunRequest,
    RightsizingAssignmentsUpdate,
    RightsizingBoardCreate,
    RightsizingBoardUpdate,
    RightsizingBucketUpdate,
    RightsizingPlanImport,
    OpportunityAcknowledgementBulkUpdate,
    OpportunityAcknowledgementUpdate,
)
from .observability import configure_logging, current_trace_id, new_trace_id, reset_trace_id, set_trace_id
from .opportunity_acknowledgements import (
    EXPORT_FIELDS as ACKNOWLEDGEMENT_EXPORT_FIELDS,
    FILTER_PATTERN as ACKNOWLEDGEMENT_FILTER_PATTERN,
    acknowledgement_actor,
    acknowledgement_export_fields,
)
from .operational_store import (
    OperationalPoolTimeout,
    SingletonLeaseUnavailable,
    WriterLeaseTimeout,
)
from .power_state import POWER_STATE_ORDER
from .cost_fields import COST_FIELDS_OPENAPI_NOTE, EXPORT_LABELS
from .report_catalog import report_catalog, validate_report_request
from .recovery import recover_database_from_latest_backup
from .synchronization import run_sync_worker
from .sql_workload_routes import router as sql_workload_router
from .storage_audit_routes import router as storage_audit_router
from .avd_routes import router as avd_router
from .virtual_tags_config_routes import router as virtual_tags_config_router
from .vm_power_hours_routes import router as vm_power_hours_router


configure_logging()


# Fail closed before any store is built (see Settings.require_operational_database).
settings.require_operational_database()
database = FluxDatabase(
    settings.database_path,
    default_azure_provider=settings.azure_provider,
    operational_database_url=(
        settings.operational_database_url
        if settings.operational_database_enabled
        else ""
    ),
    operational_duckdb_path=settings.operational_duckdb_path,
    focus_cost_enabled=settings.focus_cost_enabled,
    focus_cost_required=settings.focus_cost_required,
    connect_timeout_seconds=settings.duckdb_connect_timeout_seconds,
    # In snapshot mode a request thread must never fall back to the mutable
    # file. The embedded sync worker shares this object but belongs to the
    # write plane, so it opts out for its own thread via
    # database.mutable_read_plane() rather than getting a second handle.
    require_snapshot_for_reads=settings.analytics_snapshot_mode == "snapshot",
)
auth = AuthService(settings)
intelligence_assistant = IntelligenceAssistant(database, settings)
snapshot_manager = None
if settings.analytics_snapshot_mode == "snapshot":
    from .analytics_snapshot import AnalyticsSnapshotManager, storage_from_settings

    snapshot_manager = AnalyticsSnapshotManager(
        database,
        storage_from_settings(settings),
        settings.analytics_snapshot_cache_directory,
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Fail-closed config validation — #38 #35: typos and missing snapshot
    # mode must crash the process at boot, not silently misconfigure.
    settings.validate()
    if settings.recover_database_from_latest_backup:
        recovery = recover_database_from_latest_backup(
            settings.database_path,
            account_url=settings.backup_storage_account_url,
            container_name=settings.backup_container,
            managed_identity_client_id=settings.managed_identity_client_id,
        )
        if recovery.restored:
            logging.getLogger(__name__).warning(
                "Restored %s with %s current resources. Preserved damaged database at %s.",
                recovery.backup_name,
                f"{recovery.resource_count:,}",
                recovery.preserved_path,
            )
        else:
            logging.getLogger(__name__).info(
                "Database recovery flag is enabled, but the current database is healthy with %s current resources.",
                f"{recovery.resource_count:,}",
            )
    # Always ensure operational schema exists (idempotent CREATE TABLE IF NOT EXISTS).
    # In production the web process skips DuckDB init but must still create new
    # PostgreSQL tables added between deployments.
    database.init_operational()
    if not settings.operational_database_enabled:
        database.init()
    # Materialized "current" tables must exist, but only this process may
    # build them. In snapshot mode the published snapshot already contains
    # them, built by the singleton writer, so the web must not open the
    # mutable database for writing at all: doing so made every instance
    # contend for the writer lease on boot and, when that file was damaged,
    # crashed startup outright (DuckDB raises on connect, before any query).
    # Startup must never depend on the mutable analytical store.
    if settings.analytics_snapshot_mode != "snapshot":
        try:
            database.refresh_current_views()
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Could not refresh materialized current tables at startup: %s: %s. Serving with existing tables; the owning collector will rebuild them.",
                type(error).__name__, error,
            )
    # In production the web process is a read-only consumer of the migrated
    # PostgreSQL control plane and DuckDB analytical store. Scheduled
    # collectors own schema initialization and migrations; boot must not be
    # blocked by either database.
    # Derived confidence, valuation, drift, and right-sizing datasets are
    # refreshed by their owning collectors. Rebuilding the full analytical
    # estate here blocks every web-process restart and can exhaust the
    # constrained App Service worker before FastAPI is ready to serve.
    if settings.dev_seed:
        database.seed_demo()
    stop_event = Event()
    refresher = None
    if snapshot_manager is not None:
        # Adopt in the background. A published snapshot is multi-gigabyte, so
        # blocking startup on the download can exceed the platform's startup
        # probe and leave the site restarting instead of serving. The refresher
        # attempts adoption immediately, then polls.
        def refresh_snapshots() -> None:
            try:
                adopted = snapshot_manager.refresh_once()
                if not adopted and snapshot_manager.active_version is None:
                    logging.getLogger(__name__).warning(
                        "No approved analytical snapshot adopted yet; analytical reads are unavailable until one loads."
                    )
            except Exception as error:
                logging.getLogger(__name__).warning("Analytical snapshot adoption failed: %s", error)
            while not stop_event.is_set():
                stop_event.wait(max(5, settings.analytics_snapshot_refresh_seconds))
                if stop_event.is_set():
                    return
                try:
                    snapshot_manager.refresh_once()
                except Exception as error:
                    logging.getLogger(__name__).warning("Analytical snapshot refresh failed: %s", error)

        refresher = Thread(
            target=refresh_snapshots,
            daemon=False,
            name="flux-snapshot-refresher",
        )
        refresher.start()
    worker = None
    if settings.sync_worker_mode == "embedded":
        worker = Thread(
            target=run_sync_worker,
            args=(database, settings, stop_event),
            daemon=True,
            name="flux-embedded-sync-worker",
        )
        worker.start()
    try:
        yield
    finally:
        stop_event.set()
        # Clean up any .downloading leftovers on shutdown (#33 polish)
        try:
            if snapshot_manager is not None:
                mgr = snapshot_manager
                # AnalyticsSnapshotManager.cleanup_downloading handles both
                # local and Blob-storage leftovers via delegated hook
                if hasattr(mgr, "cleanup_downloading"):
                    mgr.cleanup_downloading()
        except Exception as exc:  # fail-open — shutdown must not crash
            try:
                logging.getLogger(__name__).warning("Snapshot cleanup on shutdown failed: %s", exc)
            except Exception:
                pass
        if refresher is not None:
            try:
                refresher.join(timeout=5)
            except Exception:
                pass
        if worker:
            worker.join(timeout=10)


app = FastAPI(
    title="Flux Cloud Intelligence API",
    version="2.0.0",
    description="Focused Azure inventory and FinOps enrichment API.",
    lifespan=lifespan,
)
# CORS: default closed; never allow '*' with credentials (spec-invalid).
# Prod origins must be set explicitly via FLUX_CORS_ORIGINS.
_cors_origins = list(settings.cors_origins)
if _cors_origins:
    if "*" in _cors_origins:
        raise RuntimeError(
            "CORS misconfiguration: FLUX_CORS_ORIGINS='*' cannot be combined with "
            "allow_credentials=True (spec-invalid; browsers reject it). "
            "Set explicit origins instead."
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "PUT", "POST", "OPTIONS"],
        allow_headers=["*"],
    )
def _rate_limit_key(request: Request) -> str:
    """Client key for rate limiting — respects App Service frontends.

    Behind Azure App Service the TCP peer is always the platform front end,
    so ``get_remote_address`` (client.host) keys every caller together and
    rate limiting becomes either a no-op or a global kill switch. When
    ``WEBSITE_SITE_NAME`` is set we are on App Service; the platform
    APPENDS the real client IP to ``X-Forwarded-For``, so the trustworthy
    entry is the LAST one — the first is whatever the caller typed, which
    made limited routes effectively unlimited (#63). Entries are length-
    and charset-capped so a hostile header cannot bloat the key store.
    When an Entra ``oid`` is present in the App Service principal header,
    it is appended so distinct users behind one egress IP get independent
    buckets.
    """
    def _sane_ip(candidate: str) -> str:
        candidate = candidate.strip()[:64]
        # IPv4/IPv6 with optional port — anything else is not an address.
        return candidate if re.fullmatch(r"[0-9A-Fa-f:.\[\]%]{3,64}", candidate) else ""

    if os.getenv("WEBSITE_SITE_NAME"):
        forwarded = request.headers.get("x-forwarded-for", "")[:512]
        if forwarded:
            client = _sane_ip(forwarded.rsplit(",", 1)[-1])
            if client:
                base = client
                # Extract oid if available — use same claim names as auth.py
                try:
                    principal = request.headers.get("x-ms-client-principal", "")
                    if principal:
                        import base64 as _b64
                        import json as _json
                        padded = principal + ("=" * (-len(principal) % 4))
                        raw = _b64.b64decode(padded, validate=True).decode("utf-8")
                        payload = _json.loads(raw)
                        for item in payload.get("claims", []):
                            typ = str(item.get("typ", "")).strip().lower()
                            if typ in ("http://schemas.microsoft.com/identity/claims/objectidentifier", "oid", "sub"):
                                val = str(item.get("val", "")).strip()[:64]
                                if val:
                                    return f"{base}:{val}"
                                break
                except Exception:
                    pass
                return base
        # No XFF but on App Service — still try oid-scoped fallback
        try:
            principal = request.headers.get("x-ms-client-principal", "")
            if principal:
                import base64 as _b64
                import json as _json
                padded = principal + ("=" * (-len(principal) % 4))
                raw = _b64.b64decode(padded, validate=True).decode("utf-8")
                payload = _json.loads(raw)
                for item in payload.get("claims", []):
                    typ = str(item.get("typ", "")).strip().lower()
                    if typ in ("http://schemas.microsoft.com/identity/claims/objectidentifier", "oid", "sub"):
                        val = str(item.get("val", "")).strip()[:64]
                        if val:
                            return f"local:{val}"
                        break
        except Exception:
            pass
    else:
        # Off App Service (dev): use remote address, but still scope by oid if present
        base = get_remote_address(request)
        try:
            principal = request.headers.get("x-ms-client-principal", "")
            if principal:
                import base64 as _b64
                import json as _json
                padded = principal + ("=" * (-len(principal) % 4))
                raw = _b64.b64decode(padded, validate=True).decode("utf-8")
                payload = _json.loads(raw)
                for item in payload.get("claims", []):
                    typ = str(item.get("typ", "")).strip().lower()
                    if typ in ("http://schemas.microsoft.com/identity/claims/objectidentifier", "oid", "sub"):
                        val = str(item.get("val", "")).strip()[:64]
                        if val:
                            return f"{base}:{val}"
                        break
        except Exception:
            pass
        return base
    return get_remote_address(request)


limiter = Limiter(key_func=_rate_limit_key, default_limits=["60/minute"])
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)
app.state.auth = auth


@app.middleware("http")
async def add_trace_id(request: Request, call_next):
    incoming = request.headers.get("x-request-id") or request.headers.get("x-correlation-id")
    trace = incoming.strip() if incoming and incoming.strip() else new_trace_id()
    token = set_trace_id(trace)
    try:
        response = await call_next(request)
    finally:
        reset_trace_id(token)
    response.headers["X-Request-Id"] = trace
    response.headers["X-Trace-Id"] = trace
    # Trusted-proxy guard: normalize X-Forwarded-For/X-Forwarded-Proto so
    # downstream code sees the same client view. Only when WEBSITE_SITE_NAME
    # is set (App Service front end) do we trust these headers; otherwise
    # they are ignored upstream in _rate_limit_key.
    return response


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # Each source is a single-quoted CSP keyword: 'self', not '''self'''. The
    # extra quotes make every source invalid, which empties the directive and
    # blocks the whole bundle -- that is what took production down on
    # 2026-08-07 between run 507 and this fix.
    #
    # The sha256 covers the inline theme bootstrap in frontend/index.html. It
    # is tied to that script's exact bytes: edit the bootstrap and this hash
    # must be regenerated or the theme silently stops applying.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'sha256-NZGMz2saKTCUsxHPLMggJJ66gKRU6wCyaQSGO25F204='; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; "
        "img-src 'self' data:; "
        "font-src 'self' data:"
    )
    if request.url.path == "/api/session":
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    elif request.url.path.startswith("/api/cost") or request.url.path.startswith("/api/reports") or request.url.path.startswith("/api/inventory"):
        # Bounded, time-based caching only. The previous ETag here was
        # derived from path+query, so it never changed when the DATA
        # changed -- every conditional request got a 304 and browsers
        # served stale report bodies for the rest of the session (found
        # 2026-08-10: a saved planning assumption vanished on reload).
        # A correct ETag needs a content or data-version hash; until one
        # exists, max-age alone gives the cheap-caching win with a
        # 60-second staleness bound instead of an unbounded one.
        response.headers["Cache-Control"] = "private, max-age=60"
    return response


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> Response:
    return JSONResponse(status_code=429, content={"detail": f"Rate limit exceeded: {exc.detail}"}, headers={"Retry-After": "60"})


@app.exception_handler(SnapshotUnavailableError)
async def snapshot_unavailable_handler(
    _: Request, __: SnapshotUnavailableError
) -> Response:
    """503 while the published analytics snapshot is still being adopted.

    Starlette resolves handlers by walking the exception's MRO, so this
    specific handler wins over the DatabaseBusyError one regardless of
    registration order. It exists to point an operator at the snapshot
    refresher rather than at a long-running writer.
    """
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": (
                "Flux is still adopting the published analytics snapshot. "
                "Retry shortly; if this persists, check the snapshot "
                "refresher and the storage account."
            ),
            "code": "snapshot_unavailable",
        },
        headers={"Retry-After": "15"},
    )


@app.exception_handler(DatabaseBusyError)
async def database_busy_handler(_: Request, error: DatabaseBusyError) -> Response:
    """Fail fast when the analytical store is behind a long-running writer.

    A bounded 503 with Retry-After replaces the historical behavior of
    hanging indefinitely on the cross-process DuckDB lease and surfacing an
    eventual 500 through the App Service front end.
    """
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": (
                "The analytical database is temporarily busy while a "
                "synchronization write completes. Retry shortly."
            ),
            "waitedSeconds": round(error.waited_seconds, 1),
        },
        headers={"Retry-After": "15"},
    )


@app.exception_handler(OperationalPoolTimeout)
@app.exception_handler(WriterLeaseTimeout)
async def operational_timeout_handler(request: Request, error: Exception) -> Response:
    """Pool exhaustion or writer-lease contention — transient, retryable."""
    waited = getattr(error, "waited", None)
    detail = str(error) or "The operational store is temporarily busy. Retry shortly."
    content: dict = {"detail": detail}
    if isinstance(waited, (int, float)):
        content["waitedSeconds"] = round(float(waited), 1)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=content,
        headers={"Retry-After": "15"},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, error: Exception) -> Response:
    """Global 500 — always JSON, never HTML, so the SPA catch-all cannot mask it."""
    # HTTPException is handled by FastAPI itself; don't override it here.
    if isinstance(error, HTTPException):
        raise error
    trace = current_trace_id() or request.headers.get("x-request-id") or request.headers.get("x-correlation-id") or new_trace_id()
    logging.getLogger("flux.api").exception(
        "Unhandled exception at %s %s requestId=%s", request.method, request.url.path, trace, exc_info=error
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error.", "code": "internal_error", "requestId": trace},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/health")
def health() -> dict[str, Any]:
    payload = {
        "status": "ok",
        "service": "flux-api",
        "version": app.version,
        "commit": settings.build_commit,
        "database": "duckdb",
        "operationalDatabase": database.operational_backend,
        "authMode": settings.auth_mode,
        "analyticsReadMode": settings.analytics_snapshot_mode,
    }
    if snapshot_manager is not None:
        payload["analyticsSnapshotVersion"] = snapshot_manager.active_version
    return payload


@app.get("/api/session")
def session(request: Request) -> dict[str, Any]:
    payload = session_from_request(request)
    # Data-currency provenance for the shell chip: which snapshot this
    # instance serves and when it was generated. Operational-store read only;
    # failures degrade to an absent block rather than failing the session.
    currency: dict[str, Any] = {"mode": settings.analytics_snapshot_mode}
    try:
        if snapshot_manager is not None:
            currency["snapshotVersion"] = snapshot_manager.active_version
            publication = database.latest_analytics_publication()
            if publication:
                currency["latestVersion"] = publication["version"]
                currency["generatedAt"] = publication["generatedAt"]
    except Exception:
        # Still degrades to a partial block, but a failing operational-store
        # read should show up in the log rather than as a quietly blank chip.
        logging.getLogger(__name__).warning(
            "Data-currency snapshot lookup failed for /api/session", exc_info=True
        )
    payload["dataCurrency"] = currency
    payload["build"] = {
        "version": settings.build_version,
        "commit": settings.build_commit,
        "env": settings.env,
    }
    # Feature flags the shell needs to know about; additive and safe to omit.
    payload["features"] = {"knowledge": bool(settings.knowledge_enabled)}
    return payload


@app.get("/api/overview", description=COST_FIELDS_OPENAPI_NOTE)
def overview(_: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    return database.overview()


@app.get("/api/overview/savings")
def overview_savings(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.overview_savings()


_POWER_STATE_PATTERN = "^(" + "|".join(POWER_STATE_ORDER) + ")?$"


@app.get("/api/inventory", description=COST_FIELDS_OPENAPI_NOTE)
@limiter.limit("60/minute")
def inventory(
    request: Request,
    search: str = Query(default="", max_length=5000),
    resource_type: str = Query(default="", alias="resourceType"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    region: str = Query(default="", max_length=100),
    virtual_tag_key: str = Query(default="", alias="virtualTagKey"),
    virtual_tag_value: str = Query(default="", alias="virtualTagValue"),
    opportunity_only: bool = Query(default=False, alias="opportunityOnly"),
    power_state: str = Query(default="", alias="powerState", pattern=_POWER_STATE_PATTERN),
    limit: int = Query(default=250, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Cost report — date contract: startDate/endDate are inclusive UTC dates shared with Explorer. Both views resolve via same period logic (availableStart/availableEnd). See v3 E-11."""
    return database.inventory(
        search=search.strip(),
        resource_type=resource_type,
        subscription_id=subscription_id,
        region=region,
        virtual_tag_key=virtual_tag_key,
        virtual_tag_value=virtual_tag_value,
        opportunity_only=opportunity_only,
        power_state=power_state,
        limit=limit,
        offset=offset,
    )


@app.get("/api/changes")
def changes(
    search: str = Query(default="", max_length=5000),
    change_type: str = Query(default="", alias="changeType"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    resource_group: str = Query(default="", alias="resourceGroup"),
    window_days: int = Query(default=7, ge=0, le=365, alias="windowDays"),
    limit: int = Query(default=250, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.changes(
        search=search.strip(),
        change_type=change_type,
        subscription_id=subscription_id,
        resource_group=resource_group,
        window_days=window_days,
        limit=limit,
        offset=offset,
    )


@app.get("/api/changes/export")
def export_changes(
    search: str = Query(default="", max_length=5000),
    change_type: str = Query(default="", alias="changeType"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    resource_group: str = Query(default="", alias="resourceGroup"),
    window_days: int = Query(default=7, ge=0, le=365, alias="windowDays"),
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    """The Inventory changes table under the page's filters, every row."""
    result = database.changes(
        search=search.strip(),
        change_type=change_type,
        subscription_id=subscription_id,
        resource_group=resource_group,
        window_days=window_days,
        limit=50_000,
        offset=0,
    )
    fields = [
        "observedAt", "changeType", "resourceName", "resourceType",
        "subscriptionName", "subscriptionId", "resourceGroup", "region",
        "changedFields", "details", "resourceId", "snapshotId",
        "previousSnapshotId", "computedAt", "methodVersion",
    ]
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for item in result["items"]:
        details = item.get("details") or {}
        row = {
            **item,
            "changedFields": "; ".join(sorted(details)) if isinstance(details, dict) else "",
            "details": json.dumps(details, default=str, sort_keys=True) if details else "",
        }
        writer.writerow({key: _csv_safe(row.get(key) if row.get(key) is not None else "") for key in fields})
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition":
                "attachment; filename=flux-inventory-changes.csv"
        },
    )


@app.get("/api/anomalies")
@app.get("/api/changes/anomalies")
def inventory_change_anomalies(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.change_anomalies()


@app.get("/api/cost/anomalies")
def cost_anomalies(
    search: str = Query(default="", max_length=5000),
    cost_type: str = Query(
        default="AmortizedCost",
        alias="costType",
        pattern="^(ActualCost|AmortizedCost)?$",
    ),
    scope_type: str = Query(
        default="",
        alias="scopeType",
        pattern="^(subscription|service|resource)?$",
    ),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    service_name: str = Query(default="", alias="serviceName"),
    severity: str = Query(default="", pattern="^(high|medium)?$"),
    anomaly_status: str = Query(
        default="anomalous",
        alias="status",
        pattern="^(anomalous|warming_up)?$",
    ),
    window_days: int = Query(default=7, ge=0, le=365, alias="windowDays"),
    limit: int = Query(default=250, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.cost_anomalies(
        search=search.strip(),
        cost_type=cost_type,
        scope_type=scope_type,
        subscription_id=subscription_id,
        service_name=service_name,
        severity=severity,
        status=anomaly_status,
        window_days=window_days,
        latency_days=settings.cost_anomaly_latency_days,
        limit=limit,
        offset=offset,
    )


@app.put("/api/cost/anomalies/review")
def review_cost_anomaly(
    payload: CostAnomalyReviewUpdate,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    user = session.get("user") or {}
    updated_by = user.get("email") or user.get("displayName") or user.get("id") or "admin"
    try:
        return database.review_cost_anomaly(
            run_id=payload.run_id,
            cost_type=payload.cost_type,
            scope_type=payload.scope_type,
            scope_id=payload.scope_id,
            review_status=payload.review_status,
            note=payload.note,
            updated_by=updated_by,
        )
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/cost/anomalies/contributors")
def cost_anomaly_contributors(
    run_id: str = Query(alias="runId"),
    cost_type: str = Query(alias="costType"),
    scope_type: str = Query(alias="scopeType"),
    scope_id: str = Query(alias="scopeId"),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {
        "items": database.cost_anomaly_contributors(
            run_id=run_id,
            cost_type=cost_type,
            scope_type=scope_type,
            scope_id=scope_id,
        )
    }


@app.get("/api/cost/anomalies/decomposition")
def cost_anomaly_decomposition(
    run_id: str = Query(alias="runId"),
    cost_type: str = Query(alias="costType"),
    scope_type: str = Query(alias="scopeType"),
    scope_id: str = Query(alias="scopeId"),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Usage-vs-rate split behind the Contributors panel.

    Same identity as /contributors; each item additionally carries
    quantityCurrent/Previous, unitPriceCurrent/Previous, usageVariance,
    rateVariance, driver (usage|rate|mixed|unknown) and
    decompositionBasis. Unknown-basis items render cost-only.
    """
    return {
        "items": database.cost_anomaly_decomposition(
            run_id=run_id,
            cost_type=cost_type,
            scope_type=scope_type,
            scope_id=scope_id,
        )
    }


@app.get("/api/semantic")
def semantic_catalog(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.semantic_catalog()


@app.get("/api/remediation/servicenow-package")
def remediation_servicenow_package(
    format: str = "json",
    minMonthlyCost: float = 0.0,
    maxTasks: int = 0,
    # Accepted-risk and snoozed opportunities are left out unless this is set.
    includeAcknowledged: bool = False,
    _: dict[str, Any] = Depends(require_admin),
) -> Any:
    package = database.remediation_package(
        allowlist=settings.remediation_signal_allowlist,
        minimum_monthly_cost=minMonthlyCost,
        include_acknowledged=includeAcknowledged,
    )
    from .remediation import (
        package_console_script,
        package_csv,
        servicenow_form_url,
    )

    package["tasks"].sort(
        key=lambda task: float(
            task["financials"].get("estimatedMonthlySavings") or 0.0
        ),
        reverse=True,
    )
    if maxTasks > 0:
        package["tasks"] = package["tasks"][:maxTasks]
    for task in package["tasks"]:
        task["servicenowFormUrl"] = servicenow_form_url(
            task,
            settings.servicenow_instance_url,
            settings.servicenow_task_table,
        )
        task["servicenowAssignmentGroup"] = settings.servicenow_assignment_group
    if format == "csv":
        return Response(
            content=package_csv(
                package["tasks"],
                assignment_group=settings.servicenow_assignment_group,
                priority=settings.servicenow_priority,
            ),
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    "attachment; filename=flux-servicenow-tasks.csv"
                )
            },
        )
    if format == "script":
        return Response(
            content=package_console_script(
                package["tasks"],
                assignment_group=settings.servicenow_assignment_group,
                table=settings.servicenow_task_table,
                priority=settings.servicenow_priority,
                configuration_item=settings.servicenow_configuration_item,
                due_days=settings.servicenow_due_days,
            ),
            media_type="text/javascript",
            headers={
                "Content-Disposition": (
                    "attachment; filename=flux-servicenow-batch.js"
                )
            },
        )
    return package


@app.get("/api/remediation/status")
def remediation_status(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return {"tasks": database.remediation_status()}


@app.post("/api/remediation/reconcile")
def remediation_reconcile(
    payload: dict[str, Any],
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    updates = payload.get("updates")
    if not isinstance(updates, list) or not updates:
        raise HTTPException(
            status_code=422, detail="updates must be a non-empty list."
        )
    return database.remediation_reconcile(updates)


@app.get("/api/virtual-tags/rules")
def virtual_tag_rules(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return {"rules": database.virtual_tag_rules()}


@app.get("/api/virtual-tags/dimensions")
def virtual_tag_dimensions(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {"dimensions": database.virtual_tag_dimensions()}


@app.post("/api/virtual-tags/dimensions")
def save_virtual_tag_dimension(
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.save_virtual_tag_dimension(payload, _principal_actor(session))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.delete("/api/virtual-tags/dimensions/{dimension_key}")
def delete_virtual_tag_dimension(
    dimension_key: str,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        database.delete_virtual_tag_dimension(dimension_key, _principal_actor(session))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return {"key": dimension_key, "status": "inactive"}


@app.post("/api/virtual-tags/rules")
def save_virtual_tag_rule(
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.save_virtual_tag_rule(
            payload, _principal_actor(session)
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/virtual-tags/rules/{rule_id}/status")
def set_virtual_tag_rule_status(
    rule_id: str,
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        database.set_virtual_tag_rule_status(
            rule_id, str(payload.get("status") or ""), _principal_actor(session)
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ruleId": rule_id, "status": payload.get("status")}


@app.delete("/api/virtual-tags/rules/{rule_id}")
def delete_virtual_tag_rule(
    rule_id: str,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        database.delete_virtual_tag_rule(rule_id, _principal_actor(session))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return {"ruleId": rule_id, "status": "inactive"}


@app.post("/api/virtual-tags/preview")
def preview_virtual_tag_rule(
    payload: dict[str, Any],
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.virtual_tags_preview(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/virtual-tags/overrides/import")
def import_virtual_tag_overrides(
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    overrides = payload.get("overrides")
    if not isinstance(overrides, list) or not overrides:
        raise HTTPException(
            status_code=422, detail="overrides must be a non-empty list."
        )
    if len(overrides) > 20000:
        raise HTTPException(
            status_code=422, detail="At most 20000 overrides per import."
        )
    return database.import_virtual_tag_overrides(
        overrides, _principal_actor(session)
    )


@app.post("/api/virtual-tags/overrides/rollback")
def rollback_virtual_tag_overrides(
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, int]:
    previous = payload.get("previous")
    if not isinstance(previous, list) or not previous:
        raise HTTPException(
            status_code=422, detail="previous must be a non-empty list."
        )
    if len(previous) > 20000:
        raise HTTPException(
            status_code=422, detail="At most 20000 rollback items per request."
        )
    return database.rollback_virtual_tag_overrides(
        previous, _principal_actor(session)
    )


@app.get("/api/virtual-tags/effective")
def effective_virtual_tags(
    resourceId: str,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {
        "resourceId": resourceId,
        "tags": database.effective_virtual_tags(resourceId),
    }


@app.get("/api/reports/virtual-tags")
def virtual_tag_report(
    dimension: str = "",
    value: str = "",
    costType: str = "AmortizedCost",
    currency: str = "",
    startDate: date | None = None,
    endDate: date | None = None,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.virtual_tag_report(
        dimension=dimension, value=value, cost_type=costType,
        currency=currency,
        start_date=startDate, end_date=endDate,
    )


@app.get("/api/reports/virtual-tags/export")
def virtual_tag_report_export(
    dimension: str = "",
    value: str = "",
    costType: str = "AmortizedCost",
    currency: str = "",
    startDate: date | None = None,
    endDate: date | None = None,
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    report = database.virtual_tag_report(
        dimension=dimension, value=value, cost_type=costType,
        currency=currency,
        start_date=startDate, end_date=endDate,
    )
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "dimension", "value", "resource_id", "resource_name",
        "subscription", "resource_group", "resource_type", "source",
        "cost", "currency", "cost_type",
    ])
    for item in report["resources"]:
        writer.writerow([
            report["dimension"], item["value"], item["resourceId"],
            item["name"], item["subscriptionName"], item["resourceGroup"],
            item["resourceType"], item["source"], item["cost"],
            report["currency"], report["costType"],
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=flux-virtual-tags.csv"},
    )


# Virtual-tag editor, configuration export/import and change-set rollback
# (api/virtual_tags_config_routes.py). Included here, before the /api
# catch-all, so its routes are not answered by api_not_found.
app.include_router(virtual_tags_config_router)
# Reports > SQL and the SQL workload tag seed (api/sql_workload_routes.py,
# docs/SQL-WORKLOADS.md).
app.include_router(sql_workload_router)
# Dormant storage audit (docs/DORMANT-STORAGE.md).
app.include_router(storage_audit_router)
app.include_router(avd_router)
# Knowledge service (api/knowledge_routes.py, assessment/knowledge-graph-spec.md).
# Mounted only behind its flag; the store is built on first request.
if settings.knowledge_enabled:
    from .knowledge_routes import router as knowledge_router

    app.include_router(knowledge_router)


@app.post("/api/semantic/expert")
def semantic_expert(
    payload: ExpertExplorerRequest,
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Natural language to validated SQL over the governed semantic views.

    The model only proposes; expert_explorer validates every statement
    (read-only, allowlisted views, no file functions) and executes with a
    row cap and watchdog. One self-correction round on validation failure.
    """
    from datetime import date as _date, datetime as _datetime
    from decimal import Decimal

    from .expert_explorer import (
        ExpertQueryError,
        run_expert_query,
        validate_expert_sql,
    )
    from .intelligence_assistant import (
        IntelligenceBudgetExceeded,
        IntelligenceProviderError,
        IntelligenceUnavailable,
    )

    from .semantic_console import correction_prompt, review_expert_sql

    _, allowed_views = intelligence_assistant._expert_catalog_text()
    history = [
        {"question": turn.question, "sql": turn.sql}
        for turn in payload.history
    ]
    validation_error = ""
    generated: dict[str, Any] = {}
    sql = ""
    warnings: list[dict[str, str]] = []
    # A valid first answer that review flagged (a virtual tag read as a
    # resource type, spend from an inventory estimate) earns one correction
    # round; it is kept so a failed retry still returns it, with warnings.
    fallback: tuple[str, dict[str, Any], list[dict[str, str]]] | None = None
    for attempt in range(2):
        try:
            generated = intelligence_assistant.expert_sql(
                payload.question, history, session, validation_error
            )
        except IntelligenceBudgetExceeded as error:
            if fallback is not None:
                break
            raise HTTPException(status_code=402, detail=str(error)) from error
        except IntelligenceUnavailable as error:
            if fallback is not None:
                break
            raise HTTPException(status_code=503, detail=str(error)) from error
        except (IntelligenceProviderError, ValueError) as error:
            if fallback is not None:
                break
            raise HTTPException(
                status_code=502,
                detail=f"SQL generation failed: {error}",
            ) from error
        try:
            sql = validate_expert_sql(
                str(generated.get("sql") or ""), allowed_views
            )
        except ExpertQueryError as error:
            validation_error = str(error)
            sql = ""
            continue
        warnings = review_expert_sql(payload.question, sql)
        if warnings and attempt == 0:
            fallback = (sql, generated, warnings)
            validation_error = correction_prompt(warnings)
            sql = ""
            continue
        break
    if not sql and fallback is not None:
        sql, generated, warnings = fallback
    if not sql:
        raise HTTPException(
            status_code=422,
            detail=(
                "The generated query could not be validated: "
                f"{validation_error}"
            ),
        )
    try:
        result = run_expert_query(database, sql)
    except ExpertQueryError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    def cell(value: Any) -> Any:
        if isinstance(value, (_datetime, _date)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return float(value)
        return value

    return {
        "question": payload.question,
        "sql": sql,
        "columns": result["columns"],
        "types": result["types"],
        "rows": [[cell(value) for value in row] for row in result["rows"]],
        "truncated": result["truncated"],
        "rowLimit": result["rowLimit"],
        "durationMs": result["durationMs"],
        "chartType": str(generated.get("chartType") or "table"),
        "xKey": str(generated.get("xKey") or ""),
        "yKeys": [str(item) for item in generated.get("yKeys") or []],
        "seriesKey": generated.get("seriesKey") or None,
        "explanation": str(generated.get("explanation") or ""),
        "assumptions": [
            str(item) for item in generated.get("assumptions") or []
        ],
        "warnings": warnings,
    }


@app.post("/api/semantic/query")
@limiter.limit("120/minute")
def semantic_query(
    request: Request,
    payload: SemanticQueryRequest,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    from .semantic_layer import SemanticQuery, SemanticQueryError

    try:
        return database.run_semantic_query(
            SemanticQuery(
                model=payload.model,
                measures=tuple(payload.measures),
                dimensions=tuple(payload.dimensions),
                filters={
                    key: tuple(values)
                    for key, values in payload.filters.items()
                },
                grain=payload.grain,
                start=payload.start,
                end=payload.end,
                limit=payload.limit,
            )
        )
    except SemanticQueryError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def _sql_cell(value: Any) -> Any:
    """JSON-safe cell for raw DuckDB rows (dates and decimals included)."""
    from datetime import date as _date, datetime as _datetime
    from decimal import Decimal

    if isinstance(value, (_datetime, _date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


@app.post("/api/semantic/sql")
@limiter.limit("60/minute")
def semantic_sql(
    request: Request,
    payload: SemanticSqlRequest,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Run user-written SQL under the same governance as Ask Flux.

    The statement passes expert_explorer.validate_expert_sql — single
    read-only SELECT, semantic views only, no file/system functions — and
    executes with the same row cap and watchdog. The console is therefore
    exactly as powerful as the model-generated path, no more.
    """
    from .expert_explorer import (
        ExpertQueryError,
        run_expert_query,
        validate_expert_sql,
    )
    from .semantic_layer import SEMANTIC_MODELS

    allowed_views = {model.view_name for model in SEMANTIC_MODELS}
    try:
        sql = validate_expert_sql(payload.sql, allowed_views)
    except ExpertQueryError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        result = run_expert_query(database, sql)
    except ExpertQueryError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    from .semantic_console import review_expert_sql

    return {
        "sql": sql,
        "columns": result["columns"],
        "types": result["types"],
        "rows": [[_sql_cell(value) for value in row] for row in result["rows"]],
        "truncated": result["truncated"],
        "rowLimit": result["rowLimit"],
        "durationMs": result["durationMs"],
        # Handwritten SQL carries no question, so only the question-free
        # review checks apply (an unscoped virtual tag view, for instance).
        "warnings": review_expert_sql("", sql),
    }


@app.get("/api/semantic/examples")
def semantic_examples(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """The console's examples gallery: the same examples the NL-to-SQL
    prompt quotes and the test suite executes."""
    from .semantic_console import console_examples

    return {"examples": console_examples()}


@app.get("/api/semantic/columns")
def semantic_view_columns(
    view: str = Query(min_length=1, max_length=120),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """A governed view's served columns and types, with their descriptions."""
    from .semantic_console import describe_view_columns

    try:
        return describe_view_columns(database, view)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/semantic/columns/values")
@limiter.limit("60/minute")
def semantic_column_values(
    request: Request,
    view: str = Query(min_length=1, max_length=120),
    column: str = Query(min_length=1, max_length=120),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Top values, or the range, of one governed column."""
    from .expert_explorer import ExpertQueryError
    from .semantic_console import sample_column_values

    try:
        return sample_column_values(database, view, column)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ExpertQueryError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/semantic/sql/export")
@limiter.limit("20/minute")
def semantic_sql_export(
    request: Request,
    payload: SemanticSqlExportRequest,
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    """Re-run console SQL for download through the governed tabular export.

    Same validator and read-only watchdog as POST /api/semantic/sql with a
    larger row cap, and _tabular_export's formula escaping and XLSX Metadata
    sheet (the SQL, row count, cap, and truncation recorded as filters).
    """
    from .expert_explorer import (
        ExpertQueryError,
        run_expert_query,
        validate_expert_sql,
    )
    from .semantic_console import (
        EXPORT_ROW_LIMIT,
        EXPORT_TIMEOUT_SECONDS,
        export_table,
    )
    from .semantic_layer import SEMANTIC_MODELS

    allowed_views = {model.view_name for model in SEMANTIC_MODELS}
    try:
        sql = validate_expert_sql(payload.sql, allowed_views)
        result = run_expert_query(
            database,
            sql,
            row_limit=EXPORT_ROW_LIMIT,
            timeout_seconds=EXPORT_TIMEOUT_SECONDS,
        )
    except ExpertQueryError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    fields, rows = export_table(result["columns"], result["rows"])
    response = _tabular_export(
        fields,
        rows,
        "flux-query",
        payload.format,
        filters={
            "sql": _csv_safe(sql),
            "rowCount": len(rows),
            "rowLimit": result["rowLimit"],
            "truncated": result["truncated"],
        },
    )
    response.headers["X-Flux-Row-Count"] = str(len(rows))
    response.headers["X-Flux-Truncated"] = (
        "true" if result["truncated"] else "false"
    )
    return response


# ---------------------------------------------------------------------------
# MCP — read-only governed tools for AI agents (issue: sprint item 11).
#
# Stateless streamable-HTTP in its JSON form: clients POST JSON-RPC and get
# application/json back (legal per the MCP spec; SSE is optional for single
# responses). Hand-rolled instead of the SDK deliberately — the surface is
# three methods over four read-only tools, and this repo vendors every prod
# dependency into App Service, so the SDK's tail is not worth the audit.
# ---------------------------------------------------------------------------

_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "semantic_catalog",
        "description": (
            "The governed semantic models: names, dimensions, measures, "
            "availability, and how fresh each model's data is (dataThrough)."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "semantic_query",
        "description": (
            "Run a governed semantic query — the same engine every Flux "
            "dashboard uses. Models/measures/dimensions come from "
            "semantic_catalog."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {"type": "string"},
                "measures": {"type": "array", "items": {"type": "string"}},
                "dimensions": {"type": "array", "items": {"type": "string"}},
                # Always accepted by SemanticQueryRequest; advertised since 2026-10-07 so
                # schema-driven clients (the HATS lane) can send them without guessing.
                "filters": {
                    "type": "object",
                    "description": (
                        "Dimension name -> list of values, compiled to IN lists; "
                        "at most 6 dimensions of 50 values each."
                    ),
                    "maxProperties": 6,
                    "additionalProperties": {
                        "type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 50,
                    },
                },
                "grain": {"type": "string", "enum": ["day", "week", "month"]},
                "start": {"type": "string", "description": "YYYY-MM-DD"},
                "end": {"type": "string", "description": "YYYY-MM-DD"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5000},
            },
            "required": ["model", "measures"],
        },
    },
    {
        "name": "semantic_sql",
        "description": (
            "Run read-only SELECT SQL against the governed semantic_* views "
            "(DuckDB dialect). Writes, DDL, file functions, and ungoverned "
            "tables are rejected; results are row-capped."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"sql": {"type": "string"}},
            "required": ["sql"],
        },
    },
    {
        "name": "source_freshness",
        "description": (
            "Latest data date per governed source, with its completeness "
            "lag — how stale each model currently is."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


# The governed FinOps lanes, served to MCP clients from the SAME definitions the
# in-app assistant uses. Derived rather than copied so the two can never drift: a
# tool added to TOOL_DEFINITIONS appears here with its real schema, and one renamed
# there cannot leave a stale name behind.
#
# Write tools are filtered out. That filter is not the only guard -- _mcp_call_tool
# hands the executor session=None, and the executor refuses WRITE_TOOL_NAMES without
# an admin session -- so a write reaching this list would still be refused. Two
# independent barriers, because MCP has no Entra sign-in to check.
_MCP_GOVERNED_TOOLS: list[dict[str, Any]] = [
    {
        "name": definition["function"]["name"],
        "description": definition["function"]["description"],
        "inputSchema": definition["function"]["parameters"],
    }
    for definition in TOOL_DEFINITIONS
    if definition.get("type") == "function"
    and definition["function"]["name"] not in WRITE_TOOL_NAMES
]
_MCP_GOVERNED_NAMES = {tool["name"] for tool in _MCP_GOVERNED_TOOLS}
_MCP_TOOLS.extend(_MCP_GOVERNED_TOOLS)


def _mcp_call_tool(name: str, arguments: dict[str, Any], caller: str = "unknown") -> Any:
    from .expert_explorer import (
        ExpertQueryError,
        run_expert_query,
        validate_expert_sql,
    )
    from .semantic_layer import (
        SEMANTIC_MODELS,
        SemanticQuery,
        SemanticQueryError,
    )

    if name == "semantic_catalog":
        return database.semantic_catalog()
    if name == "source_freshness":
        catalog = database.semantic_catalog()
        return [
            {
                "model": model["name"],
                "dataThrough": model.get("dataThrough"),
                "completenessLagDays": model.get("completenessLagDays"),
                "available": model.get("available"),
            }
            for model in catalog["models"]
        ]
    if name == "semantic_query":
        payload = SemanticQueryRequest.model_validate(arguments)
        try:
            return database.run_semantic_query(
                SemanticQuery(
                    model=payload.model,
                    measures=tuple(payload.measures),
                    dimensions=tuple(payload.dimensions),
                    filters={
                        key: tuple(values)
                        for key, values in payload.filters.items()
                    },
                    grain=payload.grain,
                    start=payload.start,
                    end=payload.end,
                    limit=payload.limit,
                )
            )
        except SemanticQueryError as error:
            raise ValueError(str(error)) from error
    if name == "semantic_sql":
        sql_text = str(arguments.get("sql") or "")
        allowed = {model.view_name for model in SEMANTIC_MODELS}
        try:
            sql_text = validate_expert_sql(sql_text, allowed)
            result = run_expert_query(database, sql_text)
        except ExpertQueryError as error:
            raise ValueError(str(error)) from error
        return {
            "sql": sql_text,
            "columns": result["columns"],
            "types": result["types"],
            "rows": [[_sql_cell(v) for v in row] for row in result["rows"]],
            "truncated": result["truncated"],
            "rowLimit": result["rowLimit"],
        }
    if name in _MCP_GOVERNED_NAMES:
        # session=None deliberately: an MCP caller has no Entra session to carry, so it
        # gets exactly the reader surface. The executor raises PermissionError for any
        # write tool on a session-less call, which is why filtering the list is a
        # convenience and not the security boundary. Audit every call with the
        # client identity (never the token) so tool use is traceable.
        logging.getLogger(__name__).info("MCP tool call: %s from %s", name, caller)
        return intelligence_assistant.tools.execute(name, arguments, session=None)
    raise LookupError(f"Unknown tool {name!r}.")


@app.post("/mcp")
@limiter.limit("120/minute")
def mcp_endpoint(request: Request, body: dict[str, Any] = Body(...)) -> Response:
    import hmac as _hmac

    if not (settings.mcp_enabled and settings.mcp_token):
        raise HTTPException(status_code=404, detail="MCP is not enabled.")
    supplied = request.headers.get("authorization", "")
    expected = f"Bearer {settings.mcp_token}"
    if not _hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Invalid MCP token.")

    method = str(body.get("method") or "")
    request_id = body.get("id")
    params = body.get("params") or {}

    def rpc_result(result: Any) -> JSONResponse:
        return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})

    def rpc_error(code: int, message: str) -> JSONResponse:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": request_id,
             "error": {"code": code, "message": message}},
        )

    if request_id is None:
        # Notifications (e.g. notifications/initialized) need no body.
        return Response(status_code=202)
    if method == "initialize":
        return rpc_result({
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "flux-finops", "version": app.version},
        })
    if method == "ping":
        return rpc_result({})
    if method == "tools/list":
        return rpc_result({"tools": _MCP_TOOLS})
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return rpc_error(-32602, "arguments must be an object")
        caller = request.client.host if request.client else "unknown"
        try:
            data = _mcp_call_tool(name, arguments, caller)
        except LookupError as error:
            return rpc_error(-32602, str(error))
        except (ValueError, ValidationError) as error:
            # Governed refusals surface as tool errors the model can read.
            return rpc_result({
                "content": [{"type": "text", "text": str(error)}],
                "isError": True,
            })
        return rpc_result({
            "content": [
                {"type": "text", "text": json.dumps(data, default=str)}
            ],
            "isError": False,
        })
    return rpc_error(-32601, f"Method {method!r} not found")


@app.get("/api/reports/cost")
@limiter.limit("60/minute")
def cost_report(
    request: Request,
    cost_type: str = Query(
        default="AmortizedCost",
        alias="costType",
        pattern="^(ActualCost|AmortizedCost)$",
    ),
    currency: str = "",
    start_date: date | None = Query(default=None, alias="startDate"),
    end_date: date | None = Query(default=None, alias="endDate"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    subscription_ids: list[str] | None = Query(default=None, alias="subscriptionIds"),
    service_name: str = Query(default="", alias="serviceName"),
    resource_id: str = Query(default="", alias="resourceId"),
    resource_group: str = Query(default="", alias="resourceGroup"),
    region: str = "",
    group_by: str = Query(default="", alias="groupBy", pattern="^(|service|subscription|resourceGroup|region|resource)$"),
    forecast_days: int = Query(default=30, ge=7, le=120, alias="forecastDays"),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=422,
            detail="startDate must be on or before endDate.",
        )
    return database.cost_report(
        cost_type=cost_type,
        currency=currency,
        start_date=start_date,
        end_date=end_date,
        subscription_id=subscription_id,
        subscription_ids=subscription_ids,
        service_name=service_name,
        resource_id=resource_id,
        resource_group=resource_group,
        region=region,
        group_by=group_by,
        forecast_latency_days=settings.cost_anomaly_latency_days,
        forecast_horizon_days=forecast_days,
    )


@app.get("/api/reports/fiscal-outlook")
def fiscal_outlook_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.fiscal_year_outlook()


@app.get("/api/alerts")
def in_app_alerts(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """The header bell: unreviewed anomalies, stale sources, budget overruns."""
    from .in_app_alerts import collect_alerts

    return collect_alerts(database, latency_days=settings.cost_anomaly_latency_days)


@app.put("/api/reports/fiscal-outlook/config")
def save_fiscal_outlook_config(
    payload: FiscalOutlookConfigUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    database.save_fiscal_outlook_config(
        fy_start_month=payload.fy_start_month,
        cost_type=payload.cost_type,
        growth_percent_monthly=payload.growth_percent_monthly,
        include_planned_savings=payload.include_planned_savings,
        savings_ramp_months=payload.savings_ramp_months,
        notes=payload.notes,
        updated_by=_principal_actor(principal),
    )
    return database.fiscal_year_outlook()


@app.get("/api/reports/fiscal-outlook/assumptions")
def planning_assumptions(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {"assumptions": database.planning_assumptions()}


@app.put("/api/reports/fiscal-outlook/assumptions")
def save_planning_assumptions(
    payload: PlanningAssumptionsUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    database.save_planning_assumptions(
        [item.model_dump(by_alias=True) for item in payload.assumptions],
        updated_by=_principal_actor(principal),
    )
    return database.fiscal_year_outlook()


@app.get("/api/reports/commitments")
@limiter.limit("60/minute")
def commitments_report(
    request: Request,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.commitment_inventory()


@app.get("/api/reports/executive-summary/export")
def executive_summary_export(
    _: dict[str, Any] = Depends(require_reader),
) -> Response:
    from .executive_export import build_executive_workbook

    content = build_executive_workbook(database)
    stamp = date.today().isoformat()
    return Response(
        content=content,
        media_type=(
            "application/vnd.openxmlformats-officedocument"
            ".spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": (
                f'attachment; filename="flux-executive-{stamp}.xlsx"'
            )
        },
    )


# Reports > Disk tiering: GET /api/reports/disk-tiering and its XLSX export
# (api/disk_tiering_api.py, docs/DISK-TIERING.md).
app.include_router(build_disk_tiering_router(database))


@app.get("/api/integrations/budget-groups")
def budget_groups(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {"groups": database.budget_groups()}


@app.put("/api/integrations/budget-groups")
def save_budget_groups(
    payload: BudgetGroupsUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return {
        "groups": database.save_budget_groups(
            [group.model_dump(by_alias=True) for group in payload.groups],
            updated_by=_principal_actor(principal),
        )
    }


@app.get("/api/reports/geography")
def geography_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.geography_cost_report()


@app.get("/api/reports/focus-cost")
def focus_cost_report(
    currency: str = "",
    start_date: date | None = Query(default=None, alias="startDate"),
    end_date: date | None = Query(default=None, alias="endDate"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    service_name: str = Query(default="", alias="serviceName"),
    resource_id: str = Query(default="", alias="resourceId"),
    charge_category: str = Query(default="", alias="chargeCategory"),
    pricing_category: str = Query(default="", alias="pricingCategory"),
    commitment_discount_type: str = Query(
        default="", alias="commitmentDiscountType"
    ),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=422,
            detail="startDate must be on or before endDate.",
        )
    return database.focus_cost_report(
        currency=currency,
        start_date=start_date,
        end_date=end_date,
        subscription_id=subscription_id,
        service_name=service_name,
        resource_id=resource_id,
        charge_category=charge_category,
        pricing_category=pricing_category,
        commitment_discount_type=commitment_discount_type,
    )


@app.get("/api/reports/budgets")
def budget_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.budget_report()


@app.get("/api/integrations/budgets")
def get_budget_targets(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return {"targets": database.budget_targets()}


@app.put("/api/integrations/budgets")
def put_budget_targets(
    payload: BudgetTargetsUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return {
        "targets": database.save_budget_targets(
            [
                {
                    "scopeType": target.scope_type,
                    "scopeId": target.scope_id,
                    "monthlyAmount": target.monthly_amount,
                    "currency": target.currency,
                }
                for target in payload.targets
            ],
            updated_by=_principal_actor(principal),
        )
    }


def _masked_key(raw_key: str) -> str:
    if not raw_key:
        return ""
    if len(raw_key) <= 4:
        return "*" * len(raw_key)
    return f"{raw_key[:3]}...{raw_key[-4:]}"


def _ai_intelligence_config_response() -> dict[str, Any]:
    override = database.ai_intelligence_config()
    provider = override["provider"] or settings.intelligence_ai_provider
    if provider == "openrouter":
        default_fast = settings.openrouter_chat_model
        default_deep = settings.openrouter_benchmark_model
    elif provider == "foundry":
        default_fast = settings.foundry_chat_model
        default_deep = settings.foundry_benchmark_model
    else:
        default_fast = settings.deepseek_chat_model
        default_deep = settings.deepseek_benchmark_model
    return {
        "provider": provider,
        "fastModel": override["fastModel"] or default_fast,
        "deepModel": override["deepModel"] or default_deep,
        "overrideActive": bool(override["provider"]),
        "updatedBy": override["updatedBy"],
        "updatedAt": override["updatedAt"],
        "keys": {
            "deepseek": {
                "configured": bool(settings.deepseek_api_key),
                "masked": _masked_key(settings.deepseek_api_key),
            },
            "openrouter": {
                "configured": bool(settings.openrouter_api_key),
                "masked": _masked_key(settings.openrouter_api_key),
            },
            "foundry": {
                "configured": bool(settings.foundry_api_key),
                "masked": _masked_key(settings.foundry_api_key),
            },
        },
    }


@app.get("/api/admin/ai-config")
def get_ai_intelligence_config(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return _ai_intelligence_config_response()


@app.put("/api/admin/ai-config")
def put_ai_intelligence_config(
    payload: AiIntelligenceConfigUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    database.save_ai_intelligence_config(
        payload.provider,
        payload.fast_model,
        payload.deep_model,
        updated_by=_principal_actor(principal),
    )
    return _ai_intelligence_config_response()


@app.get("/api/reports/unit-economics", description=COST_FIELDS_OPENAPI_NOTE)
def unit_economics_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.unit_economics_report()


@app.get("/api/reports/executive-summary")
def executive_summary(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.executive_summary()


@app.put("/api/opportunities/lifecycle")
def put_opportunity_lifecycle(
    payload: OpportunityLifecycleUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return database.set_opportunity_lifecycle(
        payload.opportunity_id,
        payload.status,
        note=payload.note,
        updated_by=_principal_actor(principal),
        resource_id=payload.resource_id,
        estimated_monthly_savings=payload.estimated_monthly_savings,
    )


@app.get("/api/opportunities/acknowledgement")
def get_opportunity_acknowledgement(
    opportunity_id: str = Query(alias="opportunityId", min_length=1, max_length=512),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    try:
        return database.opportunity_acknowledgement_detail(opportunity_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


# Acknowledgement writes are gated and attributed the way cost anomaly
# review_status is: require_admin, updated_by from the caller's identity.
@app.put("/api/opportunities/acknowledgement")
def put_opportunity_acknowledgement(
    payload: OpportunityAcknowledgementUpdate,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.set_opportunity_acknowledgement(
            payload.opportunity_id,
            status=payload.status,
            snooze_days=payload.snooze_days,
            note=payload.note,
            plan_action=payload.plan_action,
            board_id=payload.board_id,
            updated_by=acknowledgement_actor(session),
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.put("/api/opportunities/acknowledgements")
def put_opportunity_acknowledgements(
    payload: OpportunityAcknowledgementBulkUpdate,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.set_opportunity_acknowledgements(
            payload.opportunity_ids,
            status=payload.status,
            snooze_days=payload.snooze_days,
            note=payload.note,
            plan_action=payload.plan_action,
            board_id=payload.board_id,
            updated_by=acknowledgement_actor(session),
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/reports/savings")
def savings_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.savings_report()


@app.get("/api/reports/focus-analytics")
def focus_analytics_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.focus_analytics_report()


@app.get("/api/reports/commitment-utilization")
def commitment_utilization_trend(
    months: int = Query(13, ge=1, le=36),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.commitment_utilization_trend(months=months)


@app.get("/api/reports/allocation", description=COST_FIELDS_OPENAPI_NOTE)
def allocation_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.allocation_report()


@app.get("/api/reports/allocation/export")
def export_allocation_report(
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    """Chargeback CSV: one row per cost center, plus the untagged remainder.

    The shared pool is already prorated into each center's sharedAllocation,
    so it only gets its own row when no center exists to carry it. The rows
    therefore sum to the report's month-to-date total (to rounding).
    """
    report = database.allocation_report()
    if not report.get("configured"):
        raise HTTPException(
            status_code=409,
            detail="Cost allocation is not configured; add a cost-center tag in Administration.",
        )
    fields = [
        "rowType", "name", "resourceCount", "directCost",
        "sharedAllocation", "totalCost", "percentOfTotal",
    ]
    summary = report["summary"]
    total = summary["totalM2DCost"]

    def percent(amount: float) -> float | None:
        return round(amount / total * 100, 1) if total else None

    rows = [{"rowType": "cost-center", **center} for center in report["centers"]]
    if summary["sharedPool"] and not report["centers"]:
        rows.append({
            "rowType": "shared-undistributed", "name": "Shared (no cost center to carry it)",
            "resourceCount": "", "directCost": summary["sharedPool"], "sharedAllocation": "",
            "totalCost": summary["sharedPool"], "percentOfTotal": percent(summary["sharedPool"]),
        })
    rows.append({
        "rowType": "unallocated", "name": "Unallocated (no cost-center tag)",
        "resourceCount": summary["unallocatedResourceCount"],
        "directCost": summary["unallocatedCost"], "sharedAllocation": "",
        "totalCost": summary["unallocatedCost"],
        "percentOfTotal": percent(summary["unallocatedCost"]),
    })
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({
            key: _csv_safe("" if row.get(key) is None else row.get(key, ""))
            for key in fields
        })
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition":
                "attachment; filename=flux-cost-allocation.csv"
        },
    )


@app.get("/api/integrations/allocation")
def get_allocation_config(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return database.allocation_config()


@app.put("/api/integrations/allocation")
def put_allocation_config(
    payload: AllocationConfigUpdate,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return database.save_allocation_config(
        payload.cost_center_tags,
        payload.shared_values,
        unit_tag=payload.unit_tag,
        unit_label=payload.unit_label,
    )


@app.get("/api/reports/tag-hygiene", description=COST_FIELDS_OPENAPI_NOTE)
def tag_hygiene_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.tag_hygiene_report(
        required_tags=settings.intelligence_required_tags,
        excluded_types=settings.intelligence_tag_excluded_types,
    )


@app.get("/api/reports/workload")
def workload_report(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.workload_report()


@app.get("/api/reports/governance")
def governance_report(
    subscription_id: str = Query(default="", alias="subscriptionId"),
    assignment_id: str = Query(default="", alias="assignmentId"),
    compliance_state: str = Query(default="", alias="complianceState"),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.policy_report(
        subscription_id=subscription_id,
        assignment_id=assignment_id,
        compliance_state=compliance_state,
    )


@app.get("/api/reports/catalog")
def governed_report_catalog(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return report_catalog()


@app.get("/api/intelligence/status")
def intelligence_status(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return intelligence_assistant.status()


@app.post("/api/intelligence/chat")
def intelligence_chat(
    payload: IntelligenceChatRequest,
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    try:
        return intelligence_assistant.chat(
            messages=[
                {"role": item.role, "content": item.content}
                for item in payload.messages
            ],
            context=payload.context.model_dump(by_alias=True),
            model_profile=payload.model_profile,
            session=session,
        )
    except IntelligenceBudgetExceeded as error:
        raise HTTPException(status_code=429, detail=str(error)) from error
    except IntelligenceUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except IntelligenceProviderError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/intelligence/chat/stream")
@limiter.limit("30/minute")
def intelligence_chat_stream(
    request: Request,
    payload: IntelligenceChatRequest,
    session: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    """Server-sent events for Flux Intelligence (#76).

    Progress events (model passes, each governed tool with its latency,
    validation) stream as the analysis runs, ending with a `result` event
    carrying the same payload POST /api/intelligence/chat returns — the
    90-second blind spinner becomes a live feed. Errors arrive as an
    `error` event with the status the non-streaming endpoint would have
    used, because HTTP status is already committed once streaming starts.
    """
    import queue as _queue
    import threading as _threading

    events: "_queue.Queue[dict[str, Any] | None]" = _queue.Queue()

    def worker() -> None:
        try:
            result = intelligence_assistant.chat(
                messages=[
                    {"role": item.role, "content": item.content}
                    for item in payload.messages
                ],
                context=payload.context.model_dump(by_alias=True),
                model_profile=payload.model_profile,
                session=session,
                on_event=events.put,
            )
            events.put({"event": "result", "data": result})
        except IntelligenceBudgetExceeded as error:
            events.put({"event": "error", "status": 429, "detail": str(error)})
        except IntelligenceUnavailable as error:
            events.put({"event": "error", "status": 503, "detail": str(error)})
        except IntelligenceProviderError as error:
            events.put({"event": "error", "status": 502, "detail": str(error)})
        except ValueError as error:
            events.put({"event": "error", "status": 422, "detail": str(error)})
        except Exception:
            logging.getLogger("flux.intelligence").exception(
                "intelligence stream failed"
            )
            events.put({
                "event": "error", "status": 500,
                "detail": "Flux Intelligence failed unexpectedly.",
            })
        finally:
            events.put(None)

    def generate():
        _threading.Thread(target=worker, daemon=True).start()
        while True:
            try:
                item = events.get(timeout=240)
            except _queue.Empty:
                yield "data: " + json.dumps({
                    "event": "error", "status": 504,
                    "detail": "The analysis timed out.",
                }) + "\n\n"
                return
            if item is None:
                return
            yield "data: " + json.dumps(item, default=str) + "\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/intelligence/conversation")
def intelligence_conversation(
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """The caller's most recent completed exchange, for restoring the panel
    after a refresh (#77). Empty object when there is none."""
    conversation = database.intelligence_latest_conversation(
        intelligence_assistant._user_hash(session)
    )
    return conversation or {}


@app.post("/api/intelligence/feedback", status_code=status.HTTP_204_NO_CONTENT)
def intelligence_feedback(
    payload: IntelligenceFeedback,
    _: dict[str, Any] = Depends(require_reader),
) -> Response:
    if not database.record_intelligence_feedback(
        payload.request_id,
        payload.rating,
        payload.reason,
    ):
        raise HTTPException(status_code=404, detail="Intelligence request not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


_client_error_logger = logging.getLogger("flux.client_error")


def _principal_actor(session: dict[str, Any]) -> str:
    """Display name of the signed-in user, for audit attribution.

    require_reader/require_admin return the whole session; the identity
    fields live under its "user" key, not at the top level.
    """
    user = session.get("user") or {}
    return str(user.get("displayName") or user.get("email") or user.get("id") or "")


@app.post("/api/client-error", status_code=status.HTTP_204_NO_CONTENT)
def report_client_error(
    payload: ClientErrorReport,
    session: dict[str, Any] = Depends(require_reader),
) -> Response:
    # Render crashes previously died in the user's browser console; land them
    # in the application log so they can be diagnosed without a screen share.
    _client_error_logger.error(
        "client render error area=%r user=%r url=%r message=%r\n"
        "component stack:\n%s\nerror stack:\n%s",
        payload.area,
        _principal_actor(session),
        payload.url,
        payload.message,
        payload.component_stack.strip() or "(none)",
        payload.stack.strip() or "(none)",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/api/intelligence/performance", status_code=status.HTTP_204_NO_CONTENT)
def intelligence_performance(
    payload: IntelligenceClientPerformance,
    session: dict[str, Any] = Depends(require_reader),
) -> Response:
    if not intelligence_assistant.record_client_performance(
        request_id=payload.request_id,
        client_round_trip_ms=payload.client_round_trip_ms,
        client_render_ms=payload.client_render_ms,
        client_end_to_end_ms=payload.client_end_to_end_ms,
        session=session,
    ):
        raise HTTPException(status_code=404, detail="Intelligence request not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/api/intelligence/export")
@limiter.limit("30/minute")
def intelligence_export(
    request: Request,
    payload: IntelligenceExportRequest,
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    """Download one table or chart from an Ask Flux answer as CSV or XLSX.

    The rows come from the answer already shown to the reader (a Markdown
    table's source or a chart block's data), bounded to 50,000, through the
    same governed tabular export as every other Flux download: formula
    escaping and the XLSX Metadata sheet (request id, question, model,
    generation time).
    """
    from .intelligence_export import build_answer_export

    try:
        export = build_answer_export(payload, database)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    response = _tabular_export(
        export["fields"],
        export["rows"],
        export["filenameBase"],
        payload.format,
        metadata=export["metadata"],
    )
    response.headers["X-Flux-Row-Count"] = str(len(export["rows"]))
    response.headers["X-Flux-Truncated"] = "true" if export["truncated"] else "false"
    return response


@app.get("/api/intelligence/review")
def intelligence_review(
    limit: int = Query(default=25, ge=1, le=100),
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return database.intelligence_transcript_review(
        limit,
        settings.intelligence_ai_transcript_retention_days,
    )


@app.post("/api/reports/catalog/validate")
def validate_governed_report(
    payload: GovernedReportRequest,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    try:
        return validate_report_request(payload.model_dump(by_alias=True))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/evidence/opportunity")
def get_opportunity_evidence(
    opportunity_id: str = Query(alias="opportunityId"),
    output_format: str = Query(default="markdown", alias="format", pattern="^(markdown|json)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> Any:
    result = database.opportunities(
        include_governance=True,
        sort="valuation",
        direction="desc",
        limit=50_000,
        offset=0,
    )
    item = next(
        (value for value in result["items"] if value["id"] == opportunity_id),
        None,
    )
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found.")
    telemetry = (
        database.resource_telemetry(item["resourceId"])
        if item.get("resourceId")
        else None
    )
    rightsizing_result = (
        database.rightsizing_recommendations(
            resource_id=item["resourceId"],
            limit=1,
            offset=0,
        )
        if item.get("resourceId")
        else {"items": []}
    )
    rightsizing = (
        rightsizing_result["items"][0]
        if rightsizing_result["items"]
        else None
    )
    pack = opportunity_evidence(item, telemetry, rightsizing)
    if output_format == "json":
        return pack
    return Response(
        evidence_markdown(pack),
        media_type="text/markdown",
        headers={
            "Content-Disposition":
                "attachment; filename=flux-opportunity-change-request.md"
        },
    )


@app.get("/api/evidence/cost-anomaly")
def get_cost_anomaly_evidence(
    run_id: str = Query(alias="runId"),
    cost_type: str = Query(alias="costType"),
    scope_type: str = Query(alias="scopeType"),
    scope_id: str = Query(alias="scopeId"),
    output_format: str = Query(default="markdown", alias="format", pattern="^(markdown|json)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> Any:
    result = database.cost_anomalies(
        cost_type=cost_type,
        scope_type=scope_type,
        status="",
        latency_days=settings.cost_anomaly_latency_days,
        limit=50_000,
        offset=0,
    )
    item = next(
        (
            value
            for value in result["items"]
            if value["runId"] == run_id and value["scopeId"] == scope_id
        ),
        None,
    )
    if not item:
        raise HTTPException(status_code=404, detail="Cost anomaly not found.")
    pack = anomaly_evidence(item)
    pack["contributors"] = database.cost_anomaly_contributors(
        run_id=run_id,
        cost_type=cost_type,
        scope_type=scope_type,
        scope_id=scope_id,
    )
    if output_format == "json":
        return pack
    return Response(
        evidence_markdown(pack),
        media_type="text/markdown",
        headers={
            "Content-Disposition":
                "attachment; filename=flux-cost-anomaly-change-request.md"
        },
    )


@app.get("/api/telemetry/status")
def telemetry_status(_: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    return database.telemetry_status()


@app.get("/api/integrations/finops-toolkit")
def finops_toolkit_status(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.finops_toolkit_status()


@app.get("/api/integrations/cost-history")
def cost_history_status(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.cost_history_status()


@app.get("/api/integrations/cost-coverage")
def cost_history_coverage(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Day-level completeness ledger: expected vs ingested days per scope."""
    return database.cost_history_coverage(
        initial_days=settings.cost_history_initial_days,
    )


@app.get("/api/integrations/telemetry-coverage", description=COST_FIELDS_OPENAPI_NOTE)
def telemetry_coverage(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Estate telemetry coverage with uncovered VMs ranked by spend."""
    return database.telemetry_coverage_report()


@app.get("/api/vm-watch")
@limiter.limit("30/minute")
def vm_watch(
    request: Request,
    vm_ids: str = Query(default="", alias="vmIds", max_length=4000),
    window_hours: int = Query(default=6, alias="windowHours"),
    tag_key: str = Query(default="", alias="tagKey", max_length=200),
    tag_value: str = Query(default="", alias="tagValue", max_length=400),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Semi-live watchlist: PT5M platform series for pinned VMs, or for every
    VM carrying a tag (``tagKey`` + ``tagValue``).

    On-demand reads (not the snapshot store): at most ``MAX_VMS`` inventory
    VMs, 6/24 h windows, 5-minute server cache. Guest memory has no platform
    series and arrives as aged context — each metric carries its own age.
    """
    from . import vm_watch as watch
    from .jobs import _credential

    tag = (tag_key.strip(), tag_value.strip()) if tag_key.strip() and tag_value.strip() else None
    if tag is not None:
        ids, _matched = watch.vms_by_tag(database, *tag)
        if not ids:
            raise HTTPException(status_code=404, detail=f"No virtual machine carries the tag {tag[0]}={tag[1]}.")
    else:
        ids = watch.normalize_vm_ids(vm_ids)
    refused = watch.validate_request(ids, window_hours)
    if refused:
        raise HTTPException(status_code=400, detail=refused)
    credential = _credential(database.integration())
    try:
        return watch.build_payload(
            database, credential, settings.azure_management_endpoint, ids, window_hours, tag=tag
        )
    except watch.WatchUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/api/vm-watch/tags")
@limiter.limit("30/minute")
def vm_watch_tags(
    request: Request,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Tag keys and values across inventory VMs (virtual tags included), with
    how many VMs carry each, for the watch-by-tag picker."""
    from . import vm_watch as watch

    return watch.tag_catalogue(database)


@app.get("/api/integrations/cost-reconciliation")
def cost_reconciliation(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.cost_reconciliation()


@app.get("/api/operations/pipeline")
def pipeline_status(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """End-to-end data-pipeline status in one call.

    Answers "is the pipeline moving?" without log access: sync queue and
    claim ages, publication currency, staged-apply backlog, shared throttle
    state, and this instance's adopted snapshot version.
    """
    status = database.pipeline_status()
    try:
        status["costHistoryAttempts"] = database.cost_history_attempts_summary(limit=50)
    except Exception:
        status["costHistoryAttempts"] = {"attempts": [], "note": "operational store unavailable"}
    status["analyticsRead"] = {
        "mode": settings.analytics_snapshot_mode,
        "activeSnapshotVersion": (
            snapshot_manager.active_version if snapshot_manager else None
        ),
    }
    return status


@app.get("/api/operations/health")
def operational_health(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return database.operational_health()


@app.get("/api/operations/slo")
def operations_slo(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Current SLO evaluations with tracked transition state.

    The alert catalog runbook documents each objective's meaning and first
    response; the flux-alerts job notifies transitions to the webhook.
    """
    return database.slo_report(
        initial_days=settings.cost_history_initial_days,
        threshold_overrides=settings.slo_threshold_overrides,
    )


@app.get("/api/admin/database-health")
def admin_database_health(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return database.database_health()


@app.get("/api/admin/audit")
def admin_configuration_audit(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return {"entries": database.configuration_audit()}


@app.get("/api/admin/retention")
def admin_retention(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Read-only view of retention windows that are otherwise env-var only."""
    return {
        "policies": [
            {
                "name": "Ask Flux transcripts",
                "days": settings.intelligence_ai_transcript_retention_days,
                "setting": "FLUX_AI_TRANSCRIPT_RETENTION_DAYS",
                "note": "Prompts and validated replies for quality review. 0 disables storage.",
            },
            {
                "name": "Ask Flux usage metadata",
                "days": settings.intelligence_ai_retention_days,
                "setting": "FLUX_AI_USAGE_RETENTION_DAYS",
                "note": "Pseudonymous token counts, latency and cost. No prompt content.",
            },
            {
                "name": "LogicMonitor metric history",
                "days": settings.logicmonitor_metric_retention_days,
                "setting": "FLUX_LOGICMONITOR_METRIC_RETENTION_DAYS",
                "note": (
                    "Checkpointed performance samples backing right-sizing "
                    "evidence: the 14-day summary window plus a 2-day margin."
                ),
            },
            {
                "name": "Analytical snapshots",
                "days": None,
                "setting": "tiered retention",
                "note": "Newest 5 kept, then one per day for 14 days.",
            },
        ],
    }


# Sources that can run on demand: the queue-backed worker's, plus any an
# extension runs in this process itself (api/extensions). Every other
# scheduled WebJob would need Kudu access to this site to trigger, which
# would be a real privilege expansion for a convenience feature -- those stay
# read-only here.
_TRIGGERABLE_SOURCES: dict[str, str] = {
    "AzureResourceGraph": "inventory",
    "AzureAdvisor": "advisor",
    "FluxIntelligence": "intelligence",
    "AzurePolicy": "policy",
    **extensions.job_triggers(),
}


@app.get("/api/admin/jobs")
def admin_jobs(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    jobs = []
    for item in database.source_freshness():
        jobs.append(
            {
                **item,
                "triggerSource": _TRIGGERABLE_SOURCES.get(item["source"], ""),
            }
        )
    jobs.sort(key=lambda item: str(item.get("label") or ""))
    return {"jobs": jobs, "activeSync": database.active_sync()}


@app.post("/api/admin/jobs/run", status_code=status.HTTP_202_ACCEPTED)
def admin_run_job(
    payload: JobRunRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    if payload.source not in _TRIGGERABLE_SOURCES.values():
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{payload.source}' is not an on-demand source. Scheduled "
                "WebJob collectors run on their own cadence."
            ),
        )
    if extensions.runs_trigger(payload.source):
        return extensions.run_trigger(payload.source, database)
    integration = database.integration()
    if not integration["enabled"]:
        raise HTTPException(status_code=409, detail="The Azure integration is disabled.")
    if database.active_sync():
        raise HTTPException(
            status_code=409, detail="A synchronization is already running."
        )
    sync_id = database.start_sync(integration["authMode"], sources=[payload.source])
    return {"accepted": True, "syncId": sync_id, "source": payload.source}


# Powered-on hours and the AutoSchedule mapping, and the routes of any
# extension (api/extensions), included here ahead of the /api catch-all below.
app.include_router(vm_power_hours_router)
for _extension_router in extensions.routers():
    app.include_router(_extension_router)


@app.get("/api/rightsizing/boards")
def rightsizing_boards(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {"boards": database.rightsizing_boards()}


@app.post("/api/rightsizing/boards")
def create_rightsizing_board(
    payload: RightsizingBoardCreate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.create_rightsizing_board(
            payload.name,
            payload.description,
            actor=_principal_actor(principal),
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.put("/api/rightsizing/boards/{board_id}")
def rename_rightsizing_board(
    board_id: str,
    payload: RightsizingBoardUpdate,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.rename_rightsizing_board(
            board_id, payload.name, payload.description
        )
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/rightsizing/boards/{board_id}/primary")
def set_primary_rightsizing_board(
    board_id: str,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.set_primary_rightsizing_board(board_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.delete("/api/rightsizing/boards/{board_id}")
def delete_rightsizing_board(
    board_id: str,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.delete_rightsizing_board(board_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/rightsizing/boards/{board_id}/duplicate")
def duplicate_rightsizing_board(
    board_id: str,
    payload: RightsizingBoardCreate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.duplicate_rightsizing_board(
            board_id, payload.name, actor=_principal_actor(principal)
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/rightsizing/proposal/refresh")
def refresh_rightsizing_proposal(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    from .rightsizing_proposal import refresh_flux_proposal

    try:
        with database.singleton_lease("rightsizing-proposal"):
            return refresh_flux_proposal(database, force=True)
    except SingletonLeaseUnavailable as error:
        raise HTTPException(
            status_code=409,
            detail="The Flux proposal is already being refreshed.",
        ) from error


@app.get("/api/rightsizing/proposal/status")
def rightsizing_proposal_status(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    from .rightsizing_proposal import proposal_status

    return proposal_status(database)


@app.get("/api/commitments/optimizer/status")
def commitment_optimizer_status(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    from .commitment_optimizer_pipeline import optimizer_status

    return optimizer_status(database)


@app.get("/api/commitments/optimizer/runs")
def commitment_optimizer_runs(
    limit: int = Query(default=25, ge=1, le=200),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    from .commitment_optimizer_pipeline import list_optimizer_runs

    return {"runs": list_optimizer_runs(database, limit=limit)}


@app.get("/api/commitments/optimizer/runs/compare")
def commitment_optimizer_runs_compare(
    base: str = Query(min_length=1),
    compare: str = Query(min_length=1),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    from .commitment_optimizer_pipeline import compare_optimizer_runs

    try:
        return compare_optimizer_runs(database, base, compare)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/commitments/optimizer/runs")
@limiter.limit("10/minute")
async def start_commitment_optimizer_run(
    request: Request,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool

    from .commitment_optimizer_pipeline import (
        optimizer_run_detail,
        run_commitment_optimization,
    )

    # The body is validated by hand rather than declared in the signature.
    # slowapi's decorator makes FastAPI resolve this endpoint's annotations
    # in slowapi's own module namespace, so any custom model named here
    # arrives as an unresolvable ForwardRef and every request dies with a
    # 500 before the handler runs. f72dd05 ("use Body() to resolve
    # Pydantic body parsing with limiter") was an attempt at the same bug
    # and shipped exactly that 500. Only builtins and slowapi-resolvable
    # names may appear in a rate-limited signature.
    body = await request.body()
    try:
        raw = json.loads(body) if body else {}
    except json.JSONDecodeError as error:
        raise RequestValidationError(
            [{
                "loc": ("body",),
                "msg": "Request body is not valid JSON.",
                "type": "value_error.json",
            }]
        ) from error
    try:
        payload = CommitmentOptimizerRunRequest.model_validate(raw)
    except ValidationError as error:
        raise RequestValidationError(error.errors()) from error

    if not settings.commitment_optimizer_enabled:
        raise HTTPException(
            status_code=409,
            detail=(
                "The commitment optimizer is disabled. Set "
                "FLUX_COMMITMENT_OPTIMIZER_ENABLED to enable it."
            ),
        )

    def _execute() -> dict[str, Any]:
        with database.singleton_lease("commitment-optimizer"):
            result = run_commitment_optimization(
                database,
                lookback_days=payload.lookback_days,
                risk_profile=payload.risk_profile,
                term=payload.term,
                requested_by=_principal_actor(principal),
            )
        # The same shape as GET /runs/{run_id}. The pipeline's working result
        # (readiness, gates and summary at the top level, no "run") is not
        # what the page renders, so a manual run left the tiles, gates,
        # chart and history blank until a reload.
        return optimizer_run_detail(database, result["runId"])

    try:
        # The endpoint is async only so the body can be read; the heavy
        # run stays on the threadpool exactly as the previous sync def did.
        return await run_in_threadpool(_execute)
    except SingletonLeaseUnavailable as error:
        raise HTTPException(
            status_code=409,
            detail="A commitment optimizer run is already in progress.",
        ) from error


@app.get("/api/commitments/optimizer/runs/{run_id}")
def commitment_optimizer_run(
    run_id: str,
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    from .commitment_optimizer_pipeline import optimizer_run_detail

    try:
        return optimizer_run_detail(database, run_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/commitments/optimizer/runs/{run_id}/hourly")
def commitment_optimizer_run_hourly(
    run_id: str,
    limit: int = Query(default=2000, ge=1, le=2000),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {"hours": database.optimizer_hourly_evidence(run_id, limit=limit)}


@app.get("/api/commitments/optimizer/runs/{run_id}/manifest")
def commitment_optimizer_manifest(
    run_id: str,
    format: str = Query(default="json", pattern="^(json|csv)$"),
    _: dict[str, Any] = Depends(require_admin),
) -> Any:
    from .commitment_optimizer_pipeline import generate_purchase_manifest

    try:
        manifest = generate_purchase_manifest(
            database, run_id, actor="api-export"
        )
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if format == "csv":
        return Response(
            content=manifest["csv"],
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="commitment-manifest-{run_id}.csv"'
                ),
                # The CSV has no metadata rows; the count of rejected lines
                # left out is in the stored manifest JSON and here.
                "X-Flux-Excluded-Rejected-Lines": str(
                    manifest["excludedRejectedLines"]
                ),
            },
        )
    return manifest


@app.put("/api/commitments/optimizer/recommendations/{recommendation_id}/decision")
def commitment_recommendation_decision(
    recommendation_id: str,
    payload: CommitmentRecommendationDecision,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    from .commitment_optimizer_pipeline import record_recommendation_decision

    try:
        return record_recommendation_decision(
            database,
            recommendation_id,
            decision=payload.decision,
            actor=_principal_actor(principal),
            note=payload.note,
        )
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.put("/api/commitments/optimizer/overrides")
def commitment_optimizer_override(
    payload: CommitmentOptimizerOverride,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    from .commitment_optimizer_pipeline import save_optimizer_override

    try:
        return save_optimizer_override(
            database,
            target_type=payload.target_type,
            target_id=payload.target_id,
            override_type=payload.override_type,
            value=payload.value,
            reason=payload.reason,
            actor=_principal_actor(principal),
            expires_at=payload.expires_at,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/rightsizing/plan")
def rightsizing_plan(
    board_id: str = Query(default="", alias="boardId", max_length=64),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.rightsizing_plan_board(board_id)


@app.get("/api/rightsizing/plan/log")
def rightsizing_plan_log(
    board_id: str = Query(default="", alias="boardId", max_length=64),
    limit: int = Query(default=250, ge=1, le=2000),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return {"entries": database.rightsizing_plan_log(board_id, limit)}


@app.put("/api/rightsizing/plan/bucket")
def put_rightsizing_bucket(
    payload: RightsizingBucketUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.save_rightsizing_bucket(
            payload.model_dump(by_alias=True),
            updated_by=_principal_actor(principal),
        )
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.delete("/api/rightsizing/plan/bucket")
def delete_rightsizing_bucket(
    key: str = Query(min_length=1, max_length=200),
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.delete_rightsizing_bucket(
            key,
            actor=_principal_actor(principal),
        )
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.put("/api/rightsizing/plan/assignments")
def put_rightsizing_assignments(
    payload: RightsizingAssignmentsUpdate,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return database.assign_rightsizing_vms(
            [move.model_dump(by_alias=True) for move in payload.moves],
            board_id=payload.board_id,
            actor=_principal_actor(principal),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/rightsizing/plan/import")
def import_rightsizing_plan(
    payload: RightsizingPlanImport,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    dump = payload.model_dump(by_alias=True)
    try:
        return database.import_rightsizing_plan(
            dump,
            board_id=payload.board_id,
            new_board_name=payload.new_board_name,
            dry_run=payload.dry_run,
            actor="import:" + _principal_actor(principal),
        )
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/recommendations/quality")
def recommendation_quality(
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.recommendation_quality()


@app.get("/api/telemetry/resource")
def resource_telemetry(
    resource_id: str = Query(alias="resourceId"),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.resource_telemetry(resource_id)


@app.get("/api/telemetry/fleet", description=COST_FIELDS_OPENAPI_NOTE)
def fleet_telemetry(
    subscription_id: str = Query(default="", alias="subscriptionId"),
    resource_type: str = Query(default="microsoft.compute/virtualmachines", alias="resourceType"),
    region: str = Query(default="", alias="region"),
    search: str = Query(default="", max_length=5000),
    limit: int = Query(default=200, ge=1, le=500),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.fleet_telemetry(
        subscription_id=subscription_id,
        resource_type=resource_type,
        region=region,
        search=search,
        limit=limit,
    )


@app.get("/api/recommendations/rightsizing")
def rightsizing_recommendations(
    recommendation_status: str = Query(default="", alias="status"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    limit: int = Query(default=250, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.rightsizing_recommendations(
        status=recommendation_status,
        subscription_id=subscription_id,
        limit=limit,
        offset=offset,
    )


@app.get("/api/recommendations/rightsizing/export")
def export_rightsizing_recommendations(
    recommendation_status: str = Query(default="", alias="status"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    export_format: str = Query(default="csv", alias="format", pattern="^(csv|xlsx)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    result = database.rightsizing_recommendations(
        status=recommendation_status,
        subscription_id=subscription_id,
        limit=2000,
        offset=0,
    )
    fields = [
        "resourceName", "resourceId", "subscriptionName", "resourceGroup",
        "region", "status", "currentSku", "targetSku", "evidenceWindowDays",
        "coverageFlag", "telemetrySource", "cpuP95", "cpuMaximum",
        "memoryP95",
        "networkInP95", "networkOutP95", "metricCoveragePercent",
        "estimatedMonthlySaving", "currency", "valueSource", "reason",
        "computedAt", "methodVersion",
    ]
    return _tabular_export(
        fields,
        result["items"],
        "flux-rightsizing-recommendations",
        export_format,
        filters={"status": recommendation_status, "subscriptionId": subscription_id},
    )


@app.get("/api/signals/aged-snapshots")
def aged_snapshots(
    age_days: int = Query(default=settings.intelligence_snapshot_age_days, ge=1, le=3650, alias="ageDays"),
    limit: int = Query(default=2000, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.aged_snapshots(age_days=age_days, limit=limit, offset=offset)


@app.get("/api/opportunities", description=COST_FIELDS_OPENAPI_NOTE)
@limiter.limit("60/minute")
def opportunities(
    request: Request,
    search: str = Query(default="", max_length=5000),
    resource_id: str = Query(default="", alias="resourceId"),
    resource_type: str = Query(default="", alias="resourceType"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    region: str = Query(default="", max_length=100),
    source: str = "",
    category: str = "",
    kind: str = Query(default="", max_length=100),
    confidence: str = "",
    actionability: str = Query(
        default="",
        pattern="^(|actionable_now|portfolio_review|evidence_needed|governance_review)$",
    ),
    include_governance: bool = Query(default=False, alias="includeGovernance"),
    sort: str = Query(default="impact", pattern="^(impact|savings|valuation|cost|confidence|updated|resource)$"),
    direction: str = Query(default="desc", pattern="^(asc|desc)$"),
    # Acknowledged opportunities stay out of the default work queue.
    acknowledgement: str = Query(default="open", pattern=ACKNOWLEDGEMENT_FILTER_PATTERN),
    limit: int = Query(default=250, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    return database.opportunities(
        search=search.strip(),
        resource_id=resource_id.strip(),
        resource_type=resource_type,
        subscription_id=subscription_id,
        region=region,
        source=source,
        category=category,
        kind=kind.strip(),
        confidence=confidence,
        actionability=actionability,
        include_governance=include_governance,
        sort=sort,
        direction=direction,
        limit=limit,
        offset=offset,
        acknowledgement=acknowledgement,
    )


def _csv_safe(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value


def _tabular_export(
    fields: list[str],
    rows: list[dict[str, Any]],
    filename_base: str,
    export_format: str,
    filters: dict[str, Any] | None = None,
    csv_media_type: str = "text/csv",
    metadata: dict[str, Any] | None = None,
    labels: dict[str, str] | None = None,
) -> StreamingResponse:
    """Stream a governed tabular export as CSV or XLSX.

    XLSX exports carry a Metadata sheet (generation time, snapshot version,
    applied filters, and any extra ``metadata`` rows written under their
    own names) so downstream spreadsheets keep their provenance.
    ``labels`` replaces a field's header with a plain-language column name
    (the renamed cost columns, api/cost_fields.py: EXPORT_LABELS).
    """
    header = [(labels or {}).get(field, field) for field in fields]
    if export_format == "xlsx":
        from io import BytesIO

        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "Data"
        sheet.append(header)
        for row in rows:
            sheet.append([_csv_safe(row.get(key, "")) for key in fields])
        meta = book.create_sheet("Metadata")
        meta.append(["generatedAt", datetime.now(timezone.utc).isoformat()])
        meta.append(["source", "FluxFinOps governed export"])
        meta.append(["analyticsReadMode", settings.analytics_snapshot_mode])
        if snapshot_manager is not None:
            meta.append(
                ["snapshotVersion", snapshot_manager.active_version or ""]
            )
        for key, value in (metadata or {}).items():
            meta.append([str(key), _csv_safe(str(value if value is not None else ""))])
        for key, value in (filters or {}).items():
            if value not in ("", None, False):
                meta.append([f"filter:{key}", str(value)])
        buffer = BytesIO()
        book.save(buffer)
        buffer.seek(0)
        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type=(
                "application/vnd.openxmlformats-officedocument"
                ".spreadsheetml.sheet"
            ),
            headers={
                "Content-Disposition":
                    f"attachment; filename={filename_base}.xlsx"
            },
        )
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writerow(dict(zip(fields, header)))
    for row in rows:
        writer.writerow({key: _csv_safe(row.get(key, "")) for key in fields})
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type=csv_media_type,
        headers={
            "Content-Disposition":
                f"attachment; filename={filename_base}.csv"
        },
    )


@app.get("/api/inventory/export")
def export_inventory(
    search: str = Query(default="", max_length=5000),
    resource_type: str = Query(default="", alias="resourceType"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    region: str = Query(default="", max_length=100),
    virtual_tag_key: str = Query(default="", alias="virtualTagKey"),
    virtual_tag_value: str = Query(default="", alias="virtualTagValue"),
    opportunity_only: bool = Query(default=False, alias="opportunityOnly"),
    power_state: str = Query(default="", alias="powerState", pattern=_POWER_STATE_PATTERN),
    export_format: str = Query(default="csv", alias="format", pattern="^(csv|xlsx)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    fields = [
        "name", "resourceId", "resourceType", "subscriptionName",
        "subscriptionId", "resourceGroup", "region", "kind", "sku",
        # Month-to-date and last-month cost under plain-language headers
        # (api/cost_fields.py: EXPORT_LABELS). These columns were exported as
        # estimatedMonthlyCost / amortizedMonthlyCost, then mtdActualCost /
        # mtdAmortizedCost, while holding month-to-date Cost Management
        # amounts.
        "provisioningState", "managedBy", "estimatedM2DCost",
        "estimatedLastMonthCost", "amortizedM2DCost", "amortizedLastMonthCost",
        "costCurrency", "costSource",
        "utilizationPercent", "utilizationSource", "opportunityKind",
        "opportunityReason", "estimatedMonthlySavings", "observedAt", "tags",
        "effectiveVirtualTags", "powerState", "powerStateCode", "planPublisher",
    ]
    if export_format == "xlsx":
        # XLSX requires in-memory workbook; cap at 50k rows to bound memory
        result = database.inventory(
            search=search.strip(),
            resource_type=resource_type,
            subscription_id=subscription_id,
            region=region,
            virtual_tag_key=virtual_tag_key,
            virtual_tag_value=virtual_tag_value,
            opportunity_only=opportunity_only,
            power_state=power_state,
            limit=50_000,
            offset=0,
        )
        rows = []
        for item in result["items"]:
            row = dict(item)
            row["tags"] = json.dumps(item.get("tags") or {}, separators=(",", ":"), sort_keys=True)
            row["effectiveVirtualTags"] = json.dumps(item.get("effectiveVirtualTags") or {}, separators=(",", ":"), sort_keys=True)
            rows.append(row)
        return _tabular_export(fields, rows, "flux-azure-inventory", export_format, filters={
            "search": search, "resourceType": resource_type,
            "subscriptionId": subscription_id, "region": region,
            "virtualTagKey": virtual_tag_key, "virtualTagValue": virtual_tag_value,
            "opportunityOnly": opportunity_only, "powerState": power_state,
        }, labels=EXPORT_LABELS)
    # CSV: true streaming via fetchmany(1000)
    def csv_stream():
        output = StringIO()
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writerow({field: EXPORT_LABELS.get(field, field) for field in fields})
        yield output.getvalue()
        for item in database.iter_inventory_export(
            search=search.strip(), resource_type=resource_type,
            subscription_id=subscription_id, region=region,
            virtual_tag_key=virtual_tag_key, virtual_tag_value=virtual_tag_value,
            opportunity_only=opportunity_only, power_state=power_state,
        ):
            buf = StringIO()
            row = dict(item)
            row["tags"] = json.dumps(item.get("tags") or {}, separators=(",", ":"), sort_keys=True)
            row["effectiveVirtualTags"] = json.dumps(item.get("effectiveVirtualTags") or {}, separators=(",", ":"), sort_keys=True)
            w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
            w.writerow({k: _csv_safe(row.get(k, "")) for k in fields})
            yield buf.getvalue()
    return StreamingResponse(
        csv_stream(), media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=flux-azure-inventory.csv"},
    )


@app.get("/api/reports/cost/export")
def export_cost_report(
    cost_type: str = Query(
        default="AmortizedCost",
        alias="costType",
        pattern="^(ActualCost|AmortizedCost)$",
    ),
    currency: str = "",
    start_date: date | None = Query(default=None, alias="startDate"),
    end_date: date | None = Query(default=None, alias="endDate"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    service_name: str = Query(default="", alias="serviceName"),
    resource_id: str = Query(default="", alias="resourceId"),
    export_format: str = Query(default="csv", alias="format", pattern="^(csv|xlsx)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    fields = [
        "costType", "currency", "periodStart", "periodEnd",
        "subscriptionId", "resourceId", "resourceName", "resourceType",
        "resourceGroup", "region", "cost",
    ]
    if export_format == "xlsx":
        report = database.cost_report(
            cost_type=cost_type, currency=currency, start_date=start_date,
            end_date=end_date, subscription_id=subscription_id,
            service_name=service_name, resource_id=resource_id,
            forecast_latency_days=settings.cost_anomaly_latency_days,
        )
        rows = [
            {"costType": cost_type, "currency": report["summary"]["currency"],
             "periodStart": report["period"]["start"], "periodEnd": report["period"]["end"], **item}
            for item in report["resources"]
        ]
        return _tabular_export(fields, rows, "flux-cost-summary", export_format, filters={
            "costType": cost_type, "currency": currency,
            "startDate": start_date, "endDate": end_date,
            "subscriptionId": subscription_id, "serviceName": service_name, "resourceId": resource_id,
        })
    # CSV: cursor-backed streaming via fetchmany(1000)
    def csv_stream():
        output = StringIO()
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        yield output.getvalue()
        for row in database.iter_cost_export_cursor(
            cost_type=cost_type, currency=currency, start_date=start_date,
            end_date=end_date, subscription_id=subscription_id,
            service_name=service_name, resource_id=resource_id,
        ):
            buf = StringIO()
            w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
            w.writerow({k: _csv_safe(row.get(k, "")) for k in fields})
            yield buf.getvalue()
    return StreamingResponse(
        csv_stream(), media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=flux-cost-summary.csv"},
    )


@app.get("/api/reports/workload/retirement/export")
def export_retirement_report(
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    report = database.workload_report()
    output = StringIO()
    fields = [
        "resourceName", "resourceId", "resourceType", "subscriptionName",
        "resourceGroup", "region", "title", "kind", "ageDays",
        "ownershipReady", "ownershipTags", "costExposure",
        "monthlyRiskAdjustedSavings", "valuationCurrency", "confidence",
        "observedAt", "isServiceRetirement",
    ]
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for item in report["retirementCandidates"]:
        row = dict(item)
        row["ownershipTags"] = ",".join(item.get("ownershipTags") or [])
        writer.writerow({key: _csv_safe(row.get(key, "")) for key in fields})
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition":
                "attachment; filename=flux-resource-retirement.csv"
        },
    )


@app.get("/api/cost/anomalies/export")
def export_cost_anomalies(
    search: str = Query(default="", max_length=5000),
    cost_type: str = Query(default="AmortizedCost", alias="costType"),
    scope_type: str = Query(default="", alias="scopeType"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    service_name: str = Query(default="", alias="serviceName"),
    severity: str = "",
    anomaly_status: str = Query(default="anomalous", alias="status"),
    window_days: int = Query(default=0, ge=0, le=365, alias="windowDays"),
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    result = database.cost_anomalies(
        search=search.strip(),
        cost_type=cost_type,
        scope_type=scope_type,
        subscription_id=subscription_id,
        service_name=service_name,
        severity=severity,
        status=anomaly_status,
        window_days=window_days,
        latency_days=settings.cost_anomaly_latency_days,
        limit=50_000,
        offset=0,
    )
    output = StringIO()
    fields = [
        "evaluationDate", "costType", "scopeType", "scopeId",
        "subscriptionId", "resourceName", "resourceId", "resourceType",
        "resourceGroup", "serviceName", "severity", "currentAmount",
        "baselineMedian", "absoluteChange", "percentChange", "currency",
        "baselinePoints", "kScore", "reason", "reviewStatus", "reviewNote",
        "reviewedBy", "reviewedAt", "methodVersion",
    ]
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for item in result["items"]:
        writer.writerow({key: _csv_safe(item.get(key, "")) for key in fields})
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition":
                "attachment; filename=flux-cost-anomalies.csv"
        },
    )


@app.get("/api/opportunities/export")
def export_opportunities(
    search: str = Query(default="", max_length=5000),
    resource_type: str = Query(default="", alias="resourceType"),
    subscription_id: str = Query(default="", alias="subscriptionId"),
    region: str = Query(default="", max_length=100),
    source: str = "",
    category: str = "",
    kind: str = Query(default="", max_length=100),
    confidence: str = "",
    actionability: str = Query(
        default="",
        pattern="^(|actionable_now|portfolio_review|evidence_needed|governance_review)$",
    ),
    include_governance: bool = Query(default=False, alias="includeGovernance"),
    sort: str = Query(default="impact", pattern="^(impact|savings|valuation|cost|confidence|updated|resource)$"),
    direction: str = Query(default="desc", pattern="^(asc|desc)$"),
    acknowledgement: str = Query(default="open", pattern=ACKNOWLEDGEMENT_FILTER_PATTERN),
    export_format: str = Query(default="csv", alias="format", pattern="^(csv|xlsx)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> StreamingResponse:
    result = database.opportunities(
        search=search.strip(), resource_type=resource_type,
        subscription_id=subscription_id, region=region, source=source,
        category=category, kind=kind.strip(), confidence=confidence,
        actionability=actionability,
        include_governance=include_governance, sort=sort, direction=direction,
        limit=50_000, offset=0, acknowledgement=acknowledgement,
    )
    fields = [
        "source", "category", "impact", "confidence", "title", "reason",
        "resourceName", "resourceId", "resourceType", "subscriptionName",
        "subscriptionId", "resourceGroup", "region", "currentSku", "recommendedSku",
        "estimatedMonthlySavings", "annualSavingsAmount",
        # Advisor commitment alternatives are listed but excluded from savings
        # totals; without these columns a spreadsheet sum double-counts them.
        "savingsCounted", "savingsOverlapNote",
        # Cost on three explicit bases under plain-language headers
        # (api/cost_fields.py: EXPORT_LABELS). The former actualMonthlyCost
        # column held raw month-to-date cost; see "Monthly cost basis" and
        # "Field renames 2026-09" in docs/architecture.md.
        "actualM2DCost", "actualLastMonthCost", "mtdPeriodStart", "mtdPeriodEnd",
        "actualMonthlyCostRunRate", "actualMonthlyCostBasis",
        "savingsCurrency", "isCorroborated", "confidenceScore", "ageDays",
        "consecutiveCount", "reappearedAfterRemediation",
        "confidenceMethodVersion", "observedAt",
        "valuationStatus", "monthlyGrossSavings",
        "monthlyRiskAdjustedSavings", "valuationCurrency", "valuationSource",
        "valuationBasis", "valuationCostSnapshotId", "valuationCostType",
        "valuationPeriodStart", "valuationPeriodEnd",
        "valuationMethodVersion", "valuationComputedAt",
        "currentMonthlyCostRunRate", "targetMonthlyRetailCost",
        "currentCostBasis", "targetPriceBasis", "targetPriceSnapshotId",
        "targetPriceStatus", "targetHourlyPrice", "targetHoursPerMonth",
        "targetMeterId", "targetMeterName", "targetProductName",
        "targetPriceEffectiveStart", "priceOperatingSystem",
        "priceLicenseModel",
        "actionability", "actionabilityReason",
        *ACKNOWLEDGEMENT_EXPORT_FIELDS,
    ]
    return _tabular_export(
        fields,
        [
            {
                **item,
                **acknowledgement_export_fields(item),
            }
            for item in result["items"]
        ],
        "flux-opportunities",
        export_format,
        filters={
            "search": search, "resourceType": resource_type,
            "subscriptionId": subscription_id, "region": region,
            "source": source, "category": category,
            "confidence": confidence, "actionability": actionability,
            "includeGovernance": include_governance,
            "acknowledgement": acknowledgement,
        },
        labels=EXPORT_LABELS,
    )


@app.get("/api/integrations/azure")
def get_azure_integration(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return database.integration()


@app.put("/api/integrations/azure")
def put_azure_integration(
    payload: AzureIntegrationUpdate,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    value = payload.model_dump(by_alias=False)
    normalized = {
        "name": value["name"],
        "tenantId": value["tenant_id"],
        "enabled": value["enabled"],
        "authMode": value["auth_mode"],
        "subscriptions": [
            {
                "subscriptionId": item["subscription_id"],
                "label": item["label"],
            }
            for item in value["subscriptions"]
        ],
    }
    return database.save_integration(normalized)


@app.post("/api/integrations/azure/sync", status_code=status.HTTP_202_ACCEPTED)
def sync_azure(
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    integration = database.integration()
    if not integration["enabled"]:
        raise HTTPException(status_code=409, detail="The Azure integration is disabled.")
    if database.active_sync():
        raise HTTPException(status_code=409, detail="A synchronization is already running.")
    # Cost Management is deliberately collected by its own paced daily jobs.
    # Keeping it out of an ad-hoc metadata refresh prevents a user click from
    # competing for the tenant's Cost Management QPU quota.
    sync_id = database.start_sync(
        integration["authMode"],
        sources=["inventory", "advisor", "intelligence", "policy"],
    )
    return {"accepted": True, "syncId": sync_id}


@app.post("/api/dev/seed", status_code=status.HTTP_204_NO_CONTENT)
def seed_demo(
    _: dict[str, Any] = Depends(require_admin),
) -> Response:
    if not settings.dev_seed:
        raise HTTPException(status_code=404, detail="Demo seeding is disabled.")
    database.seed_demo()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def api_not_found(path: str) -> None:
    raise HTTPException(status_code=404, detail=f"Unknown API path: /api/{path}")

class _ImmutableAssets(StaticFiles):
    """Vite asset names carry a content hash, so they never change in place."""

    async def get_response(self, path: str, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def mount_frontend() -> None:
    dist = settings.frontend_dist
    assets = dist / "assets"
    if assets.exists():
        app.mount("/assets", _ImmutableAssets(directory=assets), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str) -> FileResponse:
        requested = (dist / path).resolve()
        if (
            path
            and requested.is_file()
            and str(requested).startswith(str(dist.resolve()))
        ):
            return FileResponse(requested)
        index = dist / "index.html"
        if index.exists():
            # index.html names the hashed chunks of the current build; a
            # cached copy after a deploy points at chunks that no longer
            # exist. Always revalidate it (the hashed assets can be cached).
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        raise HTTPException(
            status_code=404,
            detail="Frontend build not found. Run npm run build in frontend/.",
        )


mount_frontend()



