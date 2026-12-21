from dataclasses import dataclass, field
from datetime import date
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parent.parent

_logger = logging.getLogger("flux.config")

# ---------------------------------------------------------------------------
# Typed enums — #38
# ---------------------------------------------------------------------------

AuthMode = Literal["mock", "entra"]
AnalyticsSnapshotMode = Literal["direct", "snapshot"]
SyncWorkerMode = Literal["embedded", "external"]

_ALLOWED_AUTH_MODES: set[str] = {"mock", "entra"}
_ALLOWED_SNAPSHOT_MODES: set[str] = {"direct", "snapshot"}
_ALLOWED_SYNC_WORKER_MODES: set[str] = {"embedded", "external"}


def _resolve_build_commit() -> str:
    """Best-effort commit that baked this artifact; prefers the stamped file."""
    for candidate in (
        ROOT / "frontend" / "dist" / "version.json",
        ROOT / "frontend" / "public" / "version.json",
        ROOT / "version.json",
    ):
        try:
            if candidate.exists():
                payload = json.loads(candidate.read_text(encoding="utf-8"))
                value = str(payload.get("shortCommit") or payload.get("commit") or "").strip()
                if value:
                    return value[:12]
        except Exception:
            continue
    for env_name in ("FLUX_BUILD_COMMIT", "BUILD_SOURCEVERSION", "GITHUB_SHA"):
        value = (os.getenv(env_name) or "").strip()
        if value:
            return value[:7] if len(value) >= 40 else value[:12]
    try:
        value = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT),
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).decode().strip()
        if value:
            return value[:7]
    except Exception:
        pass
    return "dev"


# ---------------------------------------------------------------------------
# Safe numeric parsing — #17
# ---------------------------------------------------------------------------

def _parse_int_env(name: str, default: str) -> int:
    raw = os.getenv(name)
    value = default if raw is None or raw.strip() == "" else raw.strip()
    try:
        return int(value)
    except ValueError:
        raise ValueError(
            f"Invalid integer value for {name}: '{raw if raw is not None else value}' "
            f"(parsed as '{value}') — expected integer"
        ) from None


def _parse_float_env(name: str, default: str) -> float:
    raw = os.getenv(name)
    value = default if raw is None or raw.strip() == "" else raw.strip()
    try:
        return float(value)
    except ValueError:
        raise ValueError(
            f"Invalid float value for {name}: '{raw if raw is not None else value}' "
            f"(parsed as '{value}') — expected float"
        ) from None


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    if value == "":
        return False
    raise ValueError(
        f"Invalid boolean value for {name}: '{raw}' — "
        f"expected one of 1/0, true/false, yes/no, on/off"
    )


def _parse_date_env(name: str, default: str) -> date:
    """Safe ISO-date parsing — same fail-fast contract as _parse_*_env (#17).

    A typo in a date env var previously crashed at import time with a bare
    ValueError from date.fromisoformat; this names the variable instead.
    """
    raw = os.getenv(name)
    value = default if raw is None or raw.strip() == "" else raw.strip()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"Invalid date value for {name}: '{raw if raw is not None else value}' "
            f"(parsed as '{value}') — expected ISO YYYY-MM-DD"
        ) from None


def env_bool(name: str, default: bool = False) -> bool:
    """Legacy helper — now strict (raises on unknown token)."""
    return _parse_bool_env(name, default)


def _json_env(name: str) -> dict:
    """Parse a JSON-object environment variable; warn on malformed input."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        _logger.warning("Ignoring malformed JSON in %s: %s — treating as absent. Raw: %r", name, exc, raw[:200])
        return {}
    if not isinstance(value, dict):
        _logger.warning("Ignoring non-object JSON in %s: expected object, got %s — treating as absent.", name, type(value).__name__)
        return {}
    return value


def env_list(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(
        item.strip().lower()
        for item in os.getenv(name, default).split(",")
        if item.strip()
    )


def _cors_origins() -> tuple[str, ...]:
    raw = os.getenv("FLUX_CORS_ORIGINS")
    # Default closed: when unset/empty, no CORS (no middleware).
    if raw is None or raw.strip() == "":
        return ()
    items = tuple(item.strip() for item in raw.split(",") if item.strip())
    return items


def _env_str(name: str, default: str, *, lower: bool = False, strip: bool = True) -> str:
    raw = os.getenv(name)
    if raw is None:
        value = default
    else:
        value = raw.strip() if strip else raw
        if value == "":
            # Empty string is explicit empty, not default — except for env where "prod" default
            # is applied when stripped result is empty (preserves original "or prod" behaviour)
            value = default if name in {"FLUX_ENV", "FLUX_ENVIRONMENT"} and value == "" else value
    if lower:
        value = value.lower()
    return value


def _resolve_analytics_snapshot_mode() -> str:
    """Resolve FLUX_ANALYTICS_SNAPSHOT_MODE with prod-safe default — #35.

    If the variable is unset and we are in prod (WEBSITE_SITE_NAME or
    FLUX_ENV=prod), default to 'snapshot' rather than silently using 'direct'
    which would put the web on the mutable DuckDB lease path.
    """
    raw = os.getenv("FLUX_ANALYTICS_SNAPSHOT_MODE")
    if raw is None or raw.strip() == "":
        is_prod = bool(os.getenv("WEBSITE_SITE_NAME")) or (
            os.getenv("FLUX_ENV", os.getenv("FLUX_ENVIRONMENT", "prod")).strip().lower() or "prod"
        ) == "prod"
        if is_prod:
            _logger.warning(
                "FLUX_ANALYTICS_SNAPSHOT_MODE is unset in prod; defaulting to 'snapshot'. "
                "Set it explicitly to 'snapshot' (recommended) or 'direct' (dev fallback) to silence this warning."
            )
            return "snapshot"
        return "direct"
    return raw.strip().lower()


def _resolve_sync_worker_mode() -> str:
    raw = os.getenv("FLUX_SYNC_WORKER_MODE")
    if raw is None or raw.strip() == "":
        return "external" if os.getenv("WEBSITE_SITE_NAME") else "embedded"
    return raw.strip().lower()


def _resolve_env() -> str:
    return (os.getenv("FLUX_ENV", os.getenv("FLUX_ENVIRONMENT", "prod")).strip().lower() or "prod")


def _resolve_port() -> int:
    # FLUX_PORT wins over PORT (legacy). Empty string means absent — use default.
    raw_flux = os.getenv("FLUX_PORT")
    if raw_flux is not None and raw_flux.strip() != "":
        try:
            return int(raw_flux.strip())
        except ValueError:
            raise ValueError(f"Invalid integer value for FLUX_PORT: '{raw_flux}' — expected integer") from None
    raw_port = os.getenv("PORT")
    if raw_port is not None and raw_port.strip() != "":
        try:
            return int(raw_port.strip())
        except ValueError:
            raise ValueError(f"Invalid integer value for PORT: '{raw_port}' — expected integer") from None
    return 8765


@dataclass(frozen=True)
class Settings:
    # Deployment environment: prod (default) vs dev/staging. Controls the
    # Shell env chip — prod shows nothing extra, non-prod shows an amber DEV
    # badge so screenshots and bug reports are unambiguous. Same commit hash
    # on both; version.json stays 2.0.0 everywhere.
    env: str = field(default_factory=_resolve_env)
    host: str = field(default_factory=lambda: os.getenv("FLUX_HOST", "127.0.0.1"))
    port: int = field(default_factory=_resolve_port)
    database_path: Path = field(default_factory=lambda: Path(os.getenv("FLUX_DUCKDB_PATH", str(ROOT / "data" / "flux.duckdb"))))
    operational_database_url: str = field(default_factory=lambda: os.getenv("FLUX_OPERATIONAL_DATABASE_URL", "").strip())
    operational_database_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_OPERATIONAL_DATABASE_ENABLED", False))
    # Escape hatch for require_operational_database(): the deploy rollback
    # sets it together with FLUX_OPERATIONAL_DATABASE_ENABLED=false, so a
    # deliberate return to DuckDB operational state can still boot.
    allow_duckdb_operational_fallback: bool = field(default_factory=lambda: _parse_bool_env("FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK", False))
    # Knowledge service (api/knowledge, assessment/knowledge-graph-spec.md).
    # Off by default: routes, job and UI entry are all gated on this flag.
    # The store lives in PostgreSQL schema "knowledge" on the operational
    # server by default, with its own bounded pool; a DuckDB file backs dev.
    knowledge_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_KNOWLEDGE_ENABLED", False))
    knowledge_database_url: str = field(default_factory=lambda: (os.getenv("FLUX_KNOWLEDGE_DATABASE_URL") or os.getenv("FLUX_OPERATIONAL_DATABASE_URL") or "").strip())
    knowledge_duckdb_path: Path = field(default_factory=lambda: Path(os.getenv("FLUX_KNOWLEDGE_DUCKDB_PATH", str(ROOT / "data" / "flux-knowledge.duckdb"))))
    # VNet flow-log adapter (docs/ESTATE-MAP.md §1): the Traffic Analytics
    # workspace (customer id) to read; empty leaves the adapter off, which is
    # an incomplete result, so no TALKS_TO edge is ever closed by it.
    knowledge_flow_workspace_id: str = field(default_factory=lambda: os.getenv("FLUX_KNOWLEDGE_FLOW_WORKSPACE_ID", "").strip())
    knowledge_flow_days: int = field(default_factory=lambda: _parse_int_env("FLUX_KNOWLEDGE_FLOW_DAYS", "30"))
    knowledge_flow_min_flows: int = field(default_factory=lambda: _parse_int_env("FLUX_KNOWLEDGE_FLOW_MIN_FLOWS", "1"))
    operational_duckdb_path: Path = field(default_factory=lambda: Path(os.getenv("FLUX_OPERATIONAL_DUCKDB_PATH", os.getenv("FLUX_DUCKDB_PATH", str(ROOT / "data" / "flux.duckdb")))))
    # Web-process bound on waiting for the cross-process DuckDB lease. The
    # request fails fast with 503 + Retry-After instead of hanging behind a
    # long-running writer. Worker and CLI jobs keep the historical unbounded
    # wait; -1 disables the bound.
    duckdb_connect_timeout_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_DUCKDB_CONNECT_TIMEOUT_SECONDS", "15"))
    # Scheduled WebJobs wait this long for the analytical writer lease
    # (FluxDatabase.writer_lease()) before giving up with the retry-next-run
    # exit code. The web keeps its fail-fast 0s wait. On 2026-09-13 the FOCUS
    # import failed hard after "held elsewhere for 0.0s" because every job
    # used the fail-fast default.
    writer_lease_wait_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_WRITER_LEASE_WAIT_SECONDS", "300"))
    # Analytical snapshot publication and consumption (interim-architecture
    # plan sections 12-13). Mode "direct" keeps lease-guarded reads of the
    # mutable database; "snapshot" serves analytical reads from published
    # immutable copies so the web process never opens the writer database.
    analytics_snapshot_mode: AnalyticsSnapshotMode = field(default_factory=_resolve_analytics_snapshot_mode)  # type: ignore[assignment]
    analytics_snapshot_publish: bool = field(default_factory=lambda: _parse_bool_env("FLUX_ANALYTICS_SNAPSHOT_PUBLISH", False))
    # Apply the shipped SQL workload virtual tag after every completed
    # synchronization (idempotent; the same import the admin seed action runs).
    sql_workload_seed_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_SQL_WORKLOAD_SEED", False))
    analytics_snapshot_storage_account_url: str = field(default_factory=lambda: os.getenv("FLUX_SNAPSHOT_STORAGE_ACCOUNT_URL", "").strip())
    analytics_snapshot_container: str = field(default_factory=lambda: os.getenv("FLUX_SNAPSHOT_CONTAINER", "flux-analytics-snapshots"))
    analytics_snapshot_local_directory: Path = field(default_factory=lambda: Path(os.getenv("FLUX_SNAPSHOT_LOCAL_DIRECTORY", str(ROOT / "data" / "snapshots"))))
    # Where the publisher stages the checkpointed candidate copy before
    # validation and upload. Empty means the system temp directory; when
    # that lacks free space (>= 1.2x the database) the publisher falls back
    # to a .snapshot-staging directory next to the database file.
    analytics_snapshot_staging_directory: Path | None = field(default_factory=lambda: Path(os.environ["FLUX_SNAPSHOT_STAGING_DIRECTORY"]) if os.getenv("FLUX_SNAPSHOT_STAGING_DIRECTORY", "").strip() else None)
    # API-instance cache for downloaded snapshots. Instance-local storage
    # (for example /tmp on App Service) is preferred over the shared /home
    # mount; copies are disposable and re-downloadable.
    analytics_snapshot_cache_directory: Path = field(default_factory=lambda: Path(os.getenv("FLUX_SNAPSHOT_CACHE_DIRECTORY", str(ROOT / "data" / "snapshot-cache"))))
    analytics_snapshot_refresh_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_ANALYTICS_SNAPSHOT_REFRESH_SECONDS", "60"))
    # Durable staged analytical payloads (plan Phase 5) awaiting the
    # singleton analytics writer.
    analytics_staging_directory: Path = field(default_factory=lambda: Path(os.getenv("FLUX_ANALYTICS_STAGING_DIRECTORY", str(ROOT / "data" / "staging"))))
    analytics_snapshot_retention: int = field(default_factory=lambda: _parse_int_env("FLUX_ANALYTICS_SNAPSHOT_RETENTION", "5"))
    # Coalesce publication bursts: skip publishing when the newest approved
    # snapshot is younger than this. 0 disables coalescing.
    analytics_snapshot_min_interval_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_ANALYTICS_SNAPSHOT_MIN_INTERVAL_SECONDS", "600"))
    # Approved snapshots double as the analytical backup tier: keep the
    # newest version per UTC day this many days in addition to the newest
    # FLUX_ANALYTICS_SNAPSHOT_RETENTION versions.
    analytics_snapshot_daily_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_ANALYTICS_SNAPSHOT_DAILY_RETENTION_DAYS", "14"))
    frontend_dist: Path = field(default_factory=lambda: Path(os.getenv("FLUX_FRONTEND_DIST", str(ROOT / "frontend" / "dist"))))
    azure_provider: str = field(default_factory=lambda: os.getenv("FLUX_AZURE_PROVIDER", "local_powershell"))
    azure_powershell: str = field(default_factory=lambda: os.getenv("FLUX_AZURE_POWERSHELL", "pwsh"))
    azure_timeout_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_AZURE_TIMEOUT_SECONDS", "180"))
    azure_management_endpoint: str = field(default_factory=lambda: os.getenv("FLUX_AZURE_MANAGEMENT_ENDPOINT", "https://management.azure.com").rstrip("/"))
    cost_management_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_COST_MANAGEMENT_ENABLED", True))
    cost_management_api_version: str = field(default_factory=lambda: os.getenv("FLUX_COST_MANAGEMENT_API_VERSION", "2025-03-01"))
    cost_management_timeout_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_MANAGEMENT_TIMEOUT_SECONDS", "120"))
    cost_management_max_retries: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_MANAGEMENT_MAX_RETRIES", "5"))
    cost_management_request_delay_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_MANAGEMENT_REQUEST_DELAY_SECONDS", "20"))
    cost_management_client_type: str = field(default_factory=lambda: os.getenv("FLUX_COST_MANAGEMENT_CLIENT_TYPE", "FluxFinOps"))
    cost_management_throttle_cooldown_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_MANAGEMENT_THROTTLE_COOLDOWN_SECONDS", "30"))
    # Flux's default operating ceiling is 50% of Microsoft's currently
    # published Cost Management QPU quotas (12/10s, 60/min, 600/hour).
    cost_management_qpu_budget_10_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_MANAGEMENT_QPU_BUDGET_10_SECONDS", "6"))
    cost_management_qpu_budget_60_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_MANAGEMENT_QPU_BUDGET_60_SECONDS", "30"))
    cost_management_qpu_budget_3600_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_MANAGEMENT_QPU_BUDGET_3600_SECONDS", "300"))
    cost_history_initial_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_HISTORY_INITIAL_DAYS", "90"))
    cost_history_refresh_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_HISTORY_REFRESH_DAYS", "14"))
    cost_history_chunk_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_HISTORY_CHUNK_DAYS", "14"))
    cost_details_backfill_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_COST_DETAILS_BACKFILL_ENABLED", True))
    cost_details_max_reports_per_run: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_DETAILS_MAX_REPORTS_PER_RUN", "4"))
    cost_details_poll_interval_seconds: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_DETAILS_POLL_INTERVAL_SECONDS", "20"))
    cost_details_max_poll_attempts: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_DETAILS_MAX_POLL_ATTEMPTS", "30"))
    cost_details_current_refresh_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_DETAILS_CURRENT_REFRESH_DAYS", "7"))
    cost_coverage_requeue_months: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_COVERAGE_REQUEUE_MONTHS", "3"))
    focus_cost_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_FOCUS_COST_ENABLED", True))
    focus_cost_required: bool = field(default_factory=lambda: _parse_bool_env("FLUX_FOCUS_COST_REQUIRED", False))
    focus_storage_account_url: str = field(default_factory=lambda: os.getenv("FLUX_FOCUS_STORAGE_ACCOUNT_URL", "https://stfluxexample.blob.core.windows.net").rstrip("/"))
    focus_storage_container: str = field(default_factory=lambda: os.getenv("FLUX_FOCUS_STORAGE_CONTAINER", "cost-management"))
    focus_storage_prefix: str = field(default_factory=lambda: os.getenv("FLUX_FOCUS_STORAGE_PREFIX", "focus/").lstrip("/"))
    focus_local_path: Path | None = field(default_factory=lambda: Path(os.environ["FLUX_FOCUS_LOCAL_PATH"]) if os.getenv("FLUX_FOCUS_LOCAL_PATH") else None)
    # Price sheet exports land in the same storage account and container as
    # the FOCUS exports, under their own folder.
    price_sheet_storage_prefix: str = field(default_factory=lambda: os.getenv("FLUX_PRICESHEET_STORAGE_PREFIX", "pricesheet/").lstrip("/"))
    focus_max_manifests_per_run: int = field(default_factory=lambda: _parse_int_env("FLUX_FOCUS_MAX_MANIFESTS_PER_RUN", "16"))
    cost_anomaly_latency_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_ANOMALY_LATENCY_DAYS", "2"))
    cost_anomaly_minimum_history_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_ANOMALY_MINIMUM_HISTORY_DAYS", "28"))
    cost_anomaly_minimum_baseline_points: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_ANOMALY_MINIMUM_BASELINE_POINTS", "4"))
    cost_anomaly_baseline_weeks: int = field(default_factory=lambda: _parse_int_env("FLUX_COST_ANOMALY_BASELINE_WEEKS", "8"))
    cost_anomaly_threshold_k: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_ANOMALY_THRESHOLD_K", "3.5"))
    cost_anomaly_minimum_increase: float = field(default_factory=lambda: _parse_float_env("FLUX_COST_ANOMALY_MINIMUM_INCREASE", "10"))
    # ServiceNow target discovered 2026-08-02: standard-user access to the
    # planned_task form with assignment group CloudOps_Team. Used to build
    # pre-filled form links; no credentials are stored or used.
    servicenow_instance_url: str = field(default_factory=lambda: os.getenv("FLUX_SERVICENOW_INSTANCE_URL", "https://servicenow.example.com").rstrip("/"))
    servicenow_task_table: str = field(default_factory=lambda: os.getenv("FLUX_SERVICENOW_TASK_TABLE", "planned_task"))
    servicenow_assignment_group: str = field(default_factory=lambda: os.getenv("FLUX_SERVICENOW_ASSIGNMENT_GROUP", "CloudOps_Team"))
    # Field defaults chosen by the task owner 2026-08-03. The CI is the
    # closest existing record until a proper Azure CI exists.
    servicenow_priority: str = field(default_factory=lambda: os.getenv("FLUX_SERVICENOW_PRIORITY", "3"))
    servicenow_configuration_item: str = field(default_factory=lambda: os.getenv("FLUX_SERVICENOW_CONFIGURATION_ITEM", "Azure AD (Entra)"))
    servicenow_due_days: int = field(default_factory=lambda: _parse_int_env("FLUX_SERVICENOW_DUE_DAYS", "30"))
    # Flux Signal kinds allowed to generate planned ServiceNow remediation
    # tasks. Deliberately small; extend only after the workflow proves out.
    remediation_signal_allowlist: tuple[str, ...] = field(default_factory=lambda: tuple(item.strip() for item in os.getenv("FLUX_REMEDIATION_SIGNAL_ALLOWLIST", "unattached_disk").split(",") if item.strip()))
    # Outbound pipeline-warning notifications. Empty URL disables the
    # flux-alerts job; the URL should be a Teams/Slack incoming-webhook
    # endpoint and belongs in an app setting or Key Vault reference, never
    # in the repository.
    alert_webhook_url: str = field(default_factory=lambda: os.getenv("FLUX_ALERT_WEBHOOK_URL", "").strip())
    alert_renotify_hours: float = field(default_factory=lambda: _parse_float_env("FLUX_ALERT_RENOTIFY_HOURS", "24"))
    # Optional per-environment SLO threshold overrides as one JSON object,
    # e.g. {"cost_coverage_percent": {"warn": 99, "breach": 95}}. Objective
    # definitions live in api/slo.py; the alert catalog runbook documents
    # each objective and its first response.
    slo_threshold_overrides: dict = field(default_factory=lambda: _json_env("FLUX_SLO_THRESHOLD_OVERRIDES"))
    # Retention for the append-only analytical history tables; the daily
    # sweep never changes what *_current resolves to (see
    # FluxDatabase.prune_analytics_history).
    analytics_history_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_ANALYTICS_HISTORY_RETENTION_DAYS", "60"))
    telemetry_sample_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_TELEMETRY_SAMPLE_RETENTION_DAYS", "16"))
    sync_worker_mode: SyncWorkerMode = field(default_factory=_resolve_sync_worker_mode)  # type: ignore[assignment]
    sync_worker_poll_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_SYNC_WORKER_POLL_SECONDS", "5"))
    drift_min_baseline_points: int = field(default_factory=lambda: _parse_int_env("FLUX_DRIFT_MIN_BASELINE_POINTS", "5"))
    drift_mad_threshold: float = field(default_factory=lambda: _parse_float_env("FLUX_DRIFT_MAD_THRESHOLD", "3"))
    rightsizing_min_window_days: int = field(default_factory=lambda: _parse_int_env("FLUX_RIGHTSIZING_MIN_WINDOW_DAYS", "14"))
    rightsizing_min_coverage_percent: float = field(default_factory=lambda: _parse_float_env("FLUX_RIGHTSIZING_MIN_COVERAGE_PERCENT", "70"))
    rightsizing_idle_cpu_p95: float = field(default_factory=lambda: _parse_float_env("FLUX_RIGHTSIZING_IDLE_CPU_P95", "5"))
    rightsizing_idle_cpu_maximum: float = field(default_factory=lambda: _parse_float_env("FLUX_RIGHTSIZING_IDLE_CPU_MAXIMUM", "20"))
    rightsizing_idle_network_p95_bytes: float = field(default_factory=lambda: _parse_float_env("FLUX_RIGHTSIZING_IDLE_NETWORK_P95_BYTES", "52428800"))
    rightsizing_review_cpu_p95: float = field(default_factory=lambda: _parse_float_env("FLUX_RIGHTSIZING_REVIEW_CPU_P95", "30"))
    rightsizing_memory_review_percent: float = field(default_factory=lambda: _parse_float_env("FLUX_RIGHTSIZING_MEMORY_REVIEW_PERCENT", "80"))
    rightsizing_cpu_disagreement_percent: float = field(default_factory=lambda: _parse_float_env("FLUX_RIGHTSIZING_CPU_DISAGREEMENT_PERCENT", "20"))
    premium_disk_review_window_days: int = field(default_factory=lambda: _parse_int_env("FLUX_PREMIUM_DISK_REVIEW_WINDOW_DAYS", "30"))
    premium_disk_review_coverage_percent: float = field(default_factory=lambda: _parse_float_env("FLUX_PREMIUM_DISK_REVIEW_COVERAGE_PERCENT", "70"))
    premium_disk_review_iops_p95: float = field(default_factory=lambda: _parse_float_env("FLUX_PREMIUM_DISK_REVIEW_IOPS_P95", "20"))
    premium_disk_review_throughput_p95_bytes: float = field(default_factory=lambda: _parse_float_env("FLUX_PREMIUM_DISK_REVIEW_THROUGHPUT_P95_BYTES", "1048576"))
    telemetry_bootstrap_root: Path = field(default_factory=lambda: Path(os.getenv("FLUX_TELEMETRY_BOOTSTRAP_ROOT", "/home/data/telemetry-bootstrap" if os.getenv("WEBSITE_SITE_NAME") else str(ROOT / "data" / "telemetry-bootstrap"))))
    intelligence_snapshot_age_days: int = field(default_factory=lambda: _parse_int_env("FLUX_INTELLIGENCE_SNAPSHOT_AGE_DAYS", "30"))
    intelligence_required_tags: tuple[str, ...] = field(default_factory=lambda: env_list("FLUX_INTELLIGENCE_REQUIRED_TAGS"))
    intelligence_tag_excluded_types: tuple[str, ...] = field(default_factory=lambda: env_list("FLUX_INTELLIGENCE_TAG_EXCLUDED_TYPES"))
    finops_toolkit_ahb_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_FINOPS_TOOLKIT_AHB_ENABLED", True))
    finops_toolkit_cache_root: Path = field(default_factory=lambda: Path(os.getenv("FLUX_FINOPS_TOOLKIT_CACHE_ROOT", "/home/data/finops-toolkit" if os.getenv("WEBSITE_SITE_NAME") else str(ROOT / "data" / "finops-toolkit"))))
    retail_prices_endpoint: str = field(default_factory=lambda: os.getenv("FLUX_RETAIL_PRICES_ENDPOINT", "https://prices.azure.com/api/retail/prices").rstrip("/"))
    retail_prices_api_version: str = field(default_factory=lambda: os.getenv("FLUX_RETAIL_PRICES_API_VERSION", "2023-01-01-preview"))
    retail_prices_timeout_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_RETAIL_PRICES_TIMEOUT_SECONDS", "30"))
    retail_prices_request_delay_ms: int = field(default_factory=lambda: _parse_int_env("FLUX_RETAIL_PRICES_REQUEST_DELAY_MS", "100"))
    retail_prices_refresh_hours: int = field(default_factory=lambda: _parse_int_env("FLUX_RETAIL_PRICES_REFRESH_HOURS", "12"))
    retail_prices_hours_per_month: float = field(default_factory=lambda: _parse_float_env("FLUX_RETAIL_PRICES_HOURS_PER_MONTH", "730"))
    # retail_price_snapshots retention (api/retail_price_retention.py): rows
    # older than this are deleted unless they are a key's newest attempt or
    # newest matched price. 0 disables the sweep.
    retail_price_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_RETAIL_PRICE_RETENTION_DAYS", "90"))
    commitment_optimizer_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_COMMITMENT_OPTIMIZER_ENABLED", False))
    commitment_optimizer_lookback_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COMMITMENT_OPTIMIZER_LOOKBACK_DAYS", "30"))
    commitment_optimizer_risk_profile: str = field(default_factory=lambda: os.getenv("FLUX_COMMITMENT_OPTIMIZER_RISK_PROFILE", "balanced").lower())
    commitment_optimizer_default_term: str = field(default_factory=lambda: os.getenv("FLUX_COMMITMENT_OPTIMIZER_DEFAULT_TERM", "P1Y").upper())
    commitment_optimizer_min_monthly_savings: float = field(default_factory=lambda: _parse_float_env("FLUX_COMMITMENT_OPTIMIZER_MIN_MONTHLY_SAVINGS", "100"))
    commitment_benefit_utilization_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_COMMITMENT_BENEFIT_UTILIZATION_ENABLED", False))
    commitment_reconciliation_tolerance_pct: float = field(default_factory=lambda: _parse_float_env("FLUX_COMMITMENT_RECONCILIATION_TOLERANCE_PCT", "10"))
    commitment_optimizer_utilization_review_threshold: float = field(default_factory=lambda: _parse_float_env("FLUX_COMMITMENT_OPTIMIZER_UTILIZATION_REVIEW_THRESHOLD", "0.7"))
    commitment_optimizer_allow_expiry_utilization: float = field(default_factory=lambda: _parse_float_env("FLUX_COMMITMENT_OPTIMIZER_ALLOW_EXPIRY_UTILIZATION", "0.4"))
    commitment_optimizer_expiry_review_days: int = field(default_factory=lambda: _parse_int_env("FLUX_COMMITMENT_OPTIMIZER_EXPIRY_REVIEW_DAYS", "60"))
    commitment_optimizer_change_materiality_pct: float = field(default_factory=lambda: _parse_float_env("FLUX_COMMITMENT_OPTIMIZER_CHANGE_MATERIALITY_PCT", "10"))
    # commitments_current: the newest Reservation and the newest Savings Plan
    # inventory import must each be at most this many days old. The
    # collector runs daily, so 3 days tolerates one missed run plus jitter.
    commitment_optimizer_commitments_max_age_days: float = field(default_factory=lambda: _parse_float_env("FLUX_COMMITMENT_OPTIMIZER_COMMITMENTS_MAX_AGE_DAYS", "3"))
    # rightsizing_confident: the minimum share (percent) of the run's modeled
    # VM usage cost whose VMs have a settled right-sizing classification
    # (anything except insufficient_telemetry and warming_up).
    commitment_optimizer_rightsizing_min_coverage_percent: float = field(default_factory=lambda: _parse_float_env("FLUX_COMMITMENT_OPTIMIZER_RIGHTSIZING_MIN_COVERAGE_PERCENT", "50"))
    backup_storage_account_url: str = field(default_factory=lambda: os.getenv("FLUX_BACKUP_STORAGE_ACCOUNT_URL", "").rstrip("/"))
    backup_container: str = field(default_factory=lambda: os.getenv("FLUX_BACKUP_CONTAINER", "flux-backups"))
    backup_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_BACKUP_RETENTION_DAYS", "30"))
    recover_database_from_latest_backup: bool = field(default_factory=lambda: _parse_bool_env("FLUX_RECOVER_DATABASE_FROM_LATEST_BACKUP", False))
    azure_monitor_days: int = field(default_factory=lambda: _parse_int_env("FLUX_AZURE_MONITOR_DAYS", "14"))
    # AMA/DCR guest telemetry: the Log Analytics workspace customer ID
    # (GUID) that the Contoso AMA baseline DCRs write Perf data to
    # (prod-monitoring-westus3-law). Empty disables guest-memory
    # collection; the platform-metric path is unaffected either way. The
    # app's identity needs Log Analytics Reader on the workspace.
    ama_log_analytics_workspace_id: str = field(default_factory=lambda: os.getenv("FLUX_AMA_LOG_ANALYTICS_WORKSPACE_ID", "").strip())
    ama_telemetry_days: int = field(default_factory=lambda: _parse_int_env("FLUX_AMA_TELEMETRY_DAYS", "14"))
    # Checkpointed guest-memory collector (api/telemetry_log_analytics.py,
    # source "log_analytics", WebJob flux-telemetry-log-analytics). The same
    # workspace customer ID (GUID) as above; empty turns the adapter off.
    # The identity needs Log Analytics Reader on the workspace and Reader on
    # the subscriptions for the Resource SKUs memory catalog.
    log_analytics_workspace_id: str = field(default_factory=lambda: os.getenv("FLUX_LOG_ANALYTICS_WORKSPACE_ID", "").strip())
    log_analytics_backfill_days: int = field(default_factory=lambda: _parse_int_env("FLUX_LOG_ANALYTICS_BACKFILL_DAYS", "14"))
    log_analytics_maximum_window_hours: int = field(default_factory=lambda: _parse_int_env("FLUX_LOG_ANALYTICS_MAXIMUM_WINDOW_HOURS", "26"))
    log_analytics_chunk_hours: int = field(default_factory=lambda: _parse_int_env("FLUX_LOG_ANALYTICS_CHUNK_HOURS", "24"))
    # Azure Virtual Desktop monitoring (docs/AVD-MONITORING.md, WebJob
    # flux-avd). On by default: an estate with no host pools collects nothing.
    # The Log Analytics workspaces are discovered from the host pools'
    # diagnostic settings; the identity needs Log Analytics Reader on each.
    # FLUX_AVD_LOG_WORKSPACE_IDS adds workspace ARM ids to that discovery.
    avd_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_AVD_ENABLED", True))
    avd_log_workspace_ids: tuple[str, ...] = field(default_factory=lambda: env_list("FLUX_AVD_LOG_WORKSPACE_IDS"))
    # Workspace customer ids (GUIDs) read for session host performance
    # counters only. Empty means the AMA workspace
    # (FLUX_LOG_ANALYTICS_WORKSPACE_ID), which the baseline DCR feeds.
    avd_perf_workspace_ids: tuple[str, ...] = field(default_factory=lambda: env_list("FLUX_AVD_PERF_WORKSPACE_IDS"))
    avd_backfill_days: int = field(default_factory=lambda: _parse_int_env("FLUX_AVD_BACKFILL_DAYS", "30"))
    avd_connection_recompute_hours: int = field(default_factory=lambda: _parse_int_env("FLUX_AVD_CONNECTION_RECOMPUTE_HOURS", "48"))
    avd_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_AVD_RETENTION_DAYS", "395"))
    azure_monitor_batch_size: int = field(default_factory=lambda: _parse_int_env("FLUX_AZURE_MONITOR_BATCH_SIZE", "200"))
    logicmonitor_account: str = field(default_factory=lambda: os.getenv("FLUX_LOGICMONITOR_ACCOUNT", "").strip())
    logicmonitor_group_ids: tuple[str, ...] = field(default_factory=lambda: env_list("FLUX_LOGICMONITOR_GROUP_IDS", "4,5"))
    logicmonitor_bearer_token: str = field(default_factory=lambda: os.getenv("LM_BEARER_TOKEN", "").strip())
    logicmonitor_request_delay_ms: int = field(default_factory=lambda: _parse_int_env("FLUX_LOGICMONITOR_REQUEST_DELAY_MS", "250"))
    logicmonitor_metric_batch_size: int = field(default_factory=lambda: _parse_int_env("FLUX_LOGICMONITOR_METRIC_BATCH_SIZE", "12"))
    logicmonitor_initial_window_hours: int = field(default_factory=lambda: _parse_int_env("FLUX_LOGICMONITOR_INITIAL_WINDOW_HOURS", "8"))
    logicmonitor_maximum_window_hours: int = field(default_factory=lambda: _parse_int_env("FLUX_LOGICMONITOR_MAXIMUM_WINDOW_HOURS", "12"))
    logicmonitor_metric_history_days: int = field(default_factory=lambda: _parse_int_env("FLUX_LOGICMONITOR_METRIC_HISTORY_DAYS", "14"))
    # Nothing reads raw samples past the 14-day summary window
    # (logicmonitor_metric_history_days, anchored at the run time, which is
    # also the right-sizing evidence window); retaining 30 days doubled the
    # samples table and its memory-resident PK index for no reader, which
    # is what pushed the metrics import past the DuckDB memory cap. 16 = the
    # 14-day window plus a 2-day margin, so a sample is never pruned while a
    # summary can still read it. Keep it at least that far above
    # FLUX_LOGICMONITOR_METRIC_HISTORY_DAYS, and keep
    # FLUX_TELEMETRY_SAMPLE_RETENTION_DAYS (the daily history prune of the
    # same table) equal to it: the shorter of the two is the real retention.
    logicmonitor_metric_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_LOGICMONITOR_METRIC_RETENTION_DAYS", "16"))
    logicmonitor_maximum_instances: int = field(default_factory=lambda: _parse_int_env("FLUX_LOGICMONITOR_MAXIMUM_INSTANCES", "8"))
    managed_identity_client_id: str = field(default_factory=lambda: os.getenv("FLUX_MANAGED_IDENTITY_CLIENT_ID", os.getenv("AZURE_CLIENT_ID", "")))
    # Fail closed. A missing FLUX_AUTH_MODE used to default to "mock", which
    # resolves every anonymous caller to local-admin with full roles -- so an
    # app-settings wipe (2026-08-08) or any host that does not set
    # WEBSITE_SITE_NAME silently disabled authorization entirely. "entra" is
    # the only safe default; "mock" must now be asked for by name AND
    # unlocked with FLUX_ALLOW_MOCK_AUTH=1 (see api/auth.py).
    auth_mode: AuthMode = field(default_factory=lambda: os.getenv("FLUX_AUTH_MODE", "entra").strip().lower())  # type: ignore[assignment]
    allow_mock_auth: bool = field(default_factory=lambda: _parse_bool_env("FLUX_ALLOW_MOCK_AUTH", False))
    # x-ms-client-principal is only evidence of identity when a platform
    # front end (App Service Easy Auth) strips the client's own x-ms-*
    # headers before they reach the app. Anywhere else a caller can mint an
    # admin principal with curl (#101), so off App Service the header is
    # ignored unless the operator asserts the fronting explicitly.
    trust_easyauth_headers: bool = field(default_factory=lambda: _parse_bool_env(
        "FLUX_TRUST_EASYAUTH_HEADERS", bool(os.getenv("WEBSITE_SITE_NAME"))
    ))
    # MCP endpoint (POST /mcp): read-only governed tools for AI agents.
    # OFF unless both are set — the endpoint carries its own bearer token
    # because MCP clients cannot walk an Entra sign-in. In prod the path
    # additionally needs an Easy Auth exclusion, like /api/health.
    mcp_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_MCP_ENABLED", False))
    mcp_token: str = field(default_factory=lambda: os.getenv("FLUX_MCP_TOKEN", "").strip())
    mock_user_name: str = field(default_factory=lambda: os.getenv("FLUX_MOCK_USER_NAME", "Local Administrator"))
    mock_user_email: str = field(default_factory=lambda: os.getenv("FLUX_MOCK_USER_EMAIL", "local@flux.invalid"))
    entra_tenant_id: str = field(default_factory=lambda: os.getenv("FLUX_ENTRA_TENANT_ID", "").strip().lower())
    entra_admin_assignments: tuple[str, ...] = field(default_factory=lambda: env_list("FLUX_ENTRA_ADMIN_ASSIGNMENTS", "Flux.Admin"))
    entra_reader_assignments: tuple[str, ...] = field(default_factory=lambda: env_list("FLUX_ENTRA_READER_ASSIGNMENTS", "Flux.Reader"))
    intelligence_ai_enabled: bool = field(default_factory=lambda: _parse_bool_env("FLUX_INTELLIGENCE_AI_ENABLED", False))
    intelligence_ai_provider: str = field(default_factory=lambda: os.getenv("FLUX_AI_PROVIDER", "deepseek").strip().lower())
    deepseek_base_url: str = field(default_factory=lambda: os.getenv("FLUX_DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"))
    deepseek_api_key: str = field(default_factory=lambda: os.getenv("FLUX_DEEPSEEK_API_KEY", "").strip())
    deepseek_chat_model: str = field(default_factory=lambda: os.getenv("FLUX_DEEPSEEK_CHAT_MODEL", "deepseek-v4-flash").strip())
    deepseek_benchmark_model: str = field(default_factory=lambda: os.getenv("FLUX_DEEPSEEK_BENCHMARK_MODEL", "deepseek-v4-pro").strip())
    openrouter_api_key: str = field(default_factory=lambda: os.getenv("FLUX_OPENROUTER_API_KEY", "").strip())
    openrouter_base_url: str = field(default_factory=lambda: os.getenv("FLUX_OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/"))
    openrouter_chat_model: str = field(default_factory=lambda: os.getenv("FLUX_OPENROUTER_CHAT_MODEL", "google/gemini-2.5-flash-lite").strip())
    openrouter_benchmark_model: str = field(default_factory=lambda: os.getenv("FLUX_OPENROUTER_BENCHMARK_MODEL", "openai/gpt-4.1-mini").strip())
    foundry_endpoint: str = field(default_factory=lambda: os.getenv("FLUX_FOUNDRY_ENDPOINT", "").rstrip("/"))
    foundry_api_key: str = field(default_factory=lambda: os.getenv("FLUX_FOUNDRY_API_KEY", "").strip())
    foundry_api_version: str = field(default_factory=lambda: os.getenv("FLUX_FOUNDRY_API_VERSION", "2024-05-01-preview").strip())
    foundry_chat_model: str = field(default_factory=lambda: os.getenv("FLUX_FOUNDRY_CHAT_MODEL", "").strip())
    foundry_benchmark_model: str = field(default_factory=lambda: os.getenv("FLUX_FOUNDRY_BENCHMARK_MODEL", "").strip())
    # Claude deployments on Foundry are served through a dedicated
    # Anthropic-Messages-API-compatible route, not the OpenAI-shaped Chat
    # Completions endpoint the rest of foundry_* config targets. Left blank,
    # FoundryProvider derives this from foundry_endpoint (swap a trailing
    # "/models" for "/anthropic"); set explicitly only if that guess is wrong
    # for your resource.
    foundry_anthropic_endpoint: str = field(default_factory=lambda: os.getenv("FLUX_FOUNDRY_ANTHROPIC_ENDPOINT", "").rstrip("/"))
    foundry_anthropic_api_version: str = field(default_factory=lambda: os.getenv("FLUX_FOUNDRY_ANTHROPIC_API_VERSION", "2023-06-01").strip())
    intelligence_ai_budget_usd: float = field(default_factory=lambda: _parse_float_env("FLUX_AI_BUDGET_USD", "10"))
    intelligence_ai_stop_at_usd: float = field(default_factory=lambda: _parse_float_env("FLUX_AI_STOP_AT_USD", "8"))
    intelligence_ai_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_USAGE_RETENTION_DAYS", "30"))
    intelligence_ai_transcript_retention_days: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_TRANSCRIPT_RETENTION_DAYS", "30"))
    intelligence_ai_timeout_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_TIMEOUT_SECONDS", "90"))
    intelligence_ai_slow_request_ms: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_SLOW_REQUEST_MS", "20000"))
    intelligence_ai_max_tool_calls: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_MAX_TOOL_CALLS", "12"))
    # The Deep analysis profile ("benchmark") gets its own, larger governed
    # tool budget: a purchase-plan review over a 400-VM board needs more calls
    # than a contextual question. The fast profile keeps FLUX_AI_MAX_TOOL_CALLS.
    intelligence_ai_max_tool_calls_deep: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_MAX_TOOL_CALLS_DEEP", "24"))
    intelligence_ai_max_input_chars: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_MAX_INPUT_CHARS", "24000"))
    intelligence_ai_max_output_tokens: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_MAX_OUTPUT_TOKENS", "4096"))
    # Optional GPT-5 generation controls for the OpenAI-compatible adapter.
    # Empty (the default) means the parameter is not sent at all.
    intelligence_ai_reasoning_effort: str = field(default_factory=lambda: os.getenv("FLUX_AI_REASONING_EFFORT", "").strip().lower())
    intelligence_ai_verbosity: str = field(default_factory=lambda: os.getenv("FLUX_AI_VERBOSITY", "").strip().lower())
    intelligence_ai_tool_cache_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_AI_TOOL_CACHE_SECONDS", "30"))
    # Keep sub-$5/month signals visible for analysis, but out of the default
    # action queue. This avoids presenting thousands of pennies-per-action
    # findings as an operational backlog.
    opportunity_action_minimum_monthly_savings: float = field(default_factory=lambda: _parse_float_env("FLUX_OPPORTUNITY_ACTION_MIN_MONTHLY_SAVINGS", "5"))
    intelligence_ai_telemetry_salt: str = field(default_factory=lambda: os.getenv("FLUX_AI_TELEMETRY_SALT", "").strip())
    # Wiki.js base URL is not a secret; the API token is, and must be a Key
    # Vault reference set on the App Service directly (see .gitea/workflows/deploy.yml's
    # "Apply non-secret app settings (additive)" step) -- never in this file's default or
    # in pipeline YAML. search_documentation silently skips the live wiki
    # source when the token is blank, exactly like other optional providers.
    wiki_base_url: str = field(default_factory=lambda: os.getenv("FLUX_WIKI_BASE_URL", "https://wiki.example.com").strip().rstrip("/"))
    wiki_api_token: str = field(default_factory=lambda: os.getenv("FLUX_WIKI_API_TOKEN", "").strip())
    wiki_request_timeout_seconds: int = field(default_factory=lambda: _parse_int_env("FLUX_WIKI_TIMEOUT_SECONDS", "10"))
    auth_login_path: str = field(default_factory=lambda: os.getenv("FLUX_AUTH_LOGIN_PATH", "/.auth/login/aad"))
    auth_logout_path: str = field(default_factory=lambda: os.getenv("FLUX_AUTH_LOGOUT_PATH", "/.auth/logout"))
    cors_origins: tuple[str, ...] = field(default_factory=_cors_origins)
    dev_seed: bool = field(default_factory=lambda: _parse_bool_env("FLUX_DEV_SEED", False))
    # Stamped at build time so the running app can report its actual commit.
    build_commit: str = field(default_factory=_resolve_build_commit)
    build_version: str = "2.0.0"

    def __post_init__(self) -> None:
        # ------------------------------------------------------------------
        # Typed enum validation — #38: typos must raise ValueError at
        # construction time so a bad deploy fails loudly at boot, not
        # silently at request time.
        # ------------------------------------------------------------------
        if self.auth_mode not in _ALLOWED_AUTH_MODES:
            raise ValueError(
                f"Invalid value for FLUX_AUTH_MODE: '{self.auth_mode}' — "
                f"expected one of {sorted(_ALLOWED_AUTH_MODES)}"
            )
        if self.analytics_snapshot_mode not in _ALLOWED_SNAPSHOT_MODES:
            raise ValueError(
                f"Invalid value for FLUX_ANALYTICS_SNAPSHOT_MODE: '{self.analytics_snapshot_mode}' — "
                f"expected one of {sorted(_ALLOWED_SNAPSHOT_MODES)}"
            )
        if self.sync_worker_mode not in _ALLOWED_SYNC_WORKER_MODES:
            raise ValueError(
                f"Invalid value for FLUX_SYNC_WORKER_MODE: '{self.sync_worker_mode}' — "
                f"expected one of {sorted(_ALLOWED_SYNC_WORKER_MODES)}"
            )
        # operational_database_enabled is bool; if it was set via env var with
        # an unrecognised token, _parse_bool_env already raised. No extra check.

    def require_operational_database(self) -> None:
        """Refuse to run on App Service without the PostgreSQL operational plane.

        With the flag off or the URL empty, OperationalStore silently falls
        back to the DuckDB file, so config, audits and job claims would be
        written to the analytical plane and diverge from PostgreSQL. Like the
        auth guard, this fails closed on App Service (WEBSITE_SITE_NAME);
        FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK=1 is the explicit override the
        deploy rollback sets. Local development is unaffected.
        """
        if not os.getenv("WEBSITE_SITE_NAME", "").strip():
            return
        if self.allow_duckdb_operational_fallback:
            _logger.warning(
                "FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK is set: operational "
                "state may be served from DuckDB on App Service."
            )
            return
        problems = []
        if not self.operational_database_enabled:
            problems.append("FLUX_OPERATIONAL_DATABASE_ENABLED is not true")
        if not self.operational_database_url:
            problems.append("FLUX_OPERATIONAL_DATABASE_URL is empty")
        if problems:
            raise RuntimeError(
                "Refusing to start on App Service without the PostgreSQL "
                "operational database: " + "; ".join(problems) + ". Set "
                "FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK=1 only for a "
                "deliberate DuckDB rollback."
            )

    def validate(self) -> None:
        """Explicit startup assertion called from the FastAPI lifespan — #38.

        Re-runs the same enum checks as __post_init__ (defense in depth when
        the global ``settings`` was constructed at import time before tests
        monkeypatch env), enforces the snapshot-mode prod guard (#35), and
        logs the resolved mode at boot so the startup log is authoritative.
        """
        # Re-validate typos even for the import-time singleton.
        if self.auth_mode not in _ALLOWED_AUTH_MODES:
            raise ValueError(
                f"Invalid FLUX_AUTH_MODE: '{self.auth_mode}' — expected one of {sorted(_ALLOWED_AUTH_MODES)}"
            )
        if self.analytics_snapshot_mode not in _ALLOWED_SNAPSHOT_MODES:
            raise ValueError(
                f"Invalid FLUX_ANALYTICS_SNAPSHOT_MODE: '{self.analytics_snapshot_mode}' — expected one of {sorted(_ALLOWED_SNAPSHOT_MODES)}"
            )
        if self.sync_worker_mode not in _ALLOWED_SYNC_WORKER_MODES:
            raise ValueError(
                f"Invalid FLUX_SYNC_WORKER_MODE: '{self.sync_worker_mode}' — expected one of {sorted(_ALLOWED_SYNC_WORKER_MODES)}"
            )
        self.require_operational_database()
        # Snapshot mode boot log + prod guard — #35
        explicit = "explicit" if os.getenv("FLUX_ANALYTICS_SNAPSHOT_MODE") else "default"
        _logger.info("Analytics snapshot mode: %s (%s)", self.analytics_snapshot_mode, explicit)
        print(f"Analytics snapshot mode: {self.analytics_snapshot_mode} ({explicit})")
        is_prod = bool(os.getenv("WEBSITE_SITE_NAME")) or self.env == "prod"
        if is_prod and self.analytics_snapshot_mode == "direct":
            _logger.warning(
                "FLUX_ANALYTICS_SNAPSHOT_MODE=direct in prod — web will open the mutable DuckDB "
                "under the cross-process lease. Prefer 'snapshot' for lock-free immutable reads; "
                "direct mode is the dev fallback and should not be used in prod."
            )
            print(
                "WARNING: FLUX_ANALYTICS_SNAPSHOT_MODE=direct in prod — using lease-guarded mutable DuckDB. "
                "Set to 'snapshot' for lock-free immutable reads."
            )


settings = Settings()
