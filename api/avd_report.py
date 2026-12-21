"""Azure Virtual Desktop report payloads (docs/AVD-MONITORING.md).

One function per tab of the Virtual Desktop page, all read-only over the
published snapshot. Every payload takes the same filters (``AvdFilters``): a
window in days ending now, and optional host pool / subscription sets. The
window is applied to each fact's own time key (a connection's start, an
error's time, a host-hour).

Tables that are missing (a snapshot older than the collector) or empty make a
payload report ``status: not_collected`` rather than zeros: unknown is never
shown as none.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

import duckdb

from . import avd
from . import avd_guidance
from . import avd_store as store

MAX_DAYS = 395
DEFAULT_DAYS = 7
USER_LIMIT = 500
RECENT_ERROR_LIMIT = 200
TIMELINE_LIMIT = 500

# Reported client types, friendliest first. Unknown identifiers pass through.
CLIENT_LABELS = {
    "com.microsoft.rdc.windows.msrdc.x64": "Windows App / Remote Desktop (Windows x64)",
    "com.microsoft.rdc.windows.msrdc.x86": "Windows App / Remote Desktop (Windows x86)",
    "com.microsoft.rdc.windows.msrdc.arm64": "Windows App / Remote Desktop (Windows Arm64)",
    "com.microsoft.rdc.windowsapp.x64": "Windows App (Windows x64)",
    "com.microsoft.rdc.windowsapp.arm64": "Windows App (Windows Arm64)",
    "com.microsoft.rdc.macos": "Windows App (macOS)",
    "com.microsoft.rdc.ios": "Windows App (iOS/iPadOS)",
    "com.microsoft.rdc.android": "Windows App (Android)",
    "com.microsoft.rdc.html": "Web client",
    "com.microsoft.rdc.webclient": "Web client",
    "com.dellthin.rdc.linux": "Dell thin client (Linux)",
    "com.igel.rdc.linux": "IGEL thin client (Linux)",
    "com.microsoft.avd.teams": "Teams",
}


@dataclass(frozen=True)
class AvdFilters:
    days: int
    host_pools: tuple[str, ...]
    subscriptions: tuple[str, ...]
    end: datetime

    @property
    def start(self) -> datetime:
        return self.end - timedelta(days=self.days)

    @property
    def bucket_seconds(self) -> int:
        """Hourly buckets up to two days, daily beyond."""
        return 3600 if self.days <= 2 else 86400

    @classmethod
    def parse(
        cls,
        days: Any = DEFAULT_DAYS,
        host_pools: str | Iterable[str] = "",
        subscriptions: str | Iterable[str] = "",
        now: datetime | None = None,
    ) -> "AvdFilters":
        try:
            value = int(days)
        except (TypeError, ValueError):
            value = DEFAULT_DAYS
        return cls(
            days=max(1, min(MAX_DAYS, value)),
            host_pools=_ids(host_pools),
            subscriptions=_ids(subscriptions),
            end=(now or datetime.now(timezone.utc)).astimezone(timezone.utc),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "days": self.days,
            "windowStart": avd.iso(self.start),
            "windowEnd": avd.iso(self.end),
            "hostPools": list(self.host_pools),
            "subscriptions": list(self.subscriptions),
            "bucket": "hour" if self.bucket_seconds == 3600 else "day",
        }


def _ids(value: str | Iterable[str]) -> tuple[str, ...]:
    items = value.split(",") if isinstance(value, str) else list(value or [])
    return tuple(sorted({avd.lower_id(item) for item in items if avd.lower_id(item)}))


# ---------------------------------------------------------------- helpers


def _round(value: Any, digits: int = 1) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return round(number, digits)


def _rate(part: Any, whole: Any) -> float | None:
    """Percentage, or None when there is nothing to divide by."""
    try:
        whole = float(whole or 0)
        part = float(part or 0)
    except (TypeError, ValueError):
        return None
    return round(100.0 * part / whole, 1) if whole > 0 else None


def _safe_session_count(value: Any) -> int:
    """A session count that never raises: malformed values count as zero."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _escape_like(term: str) -> str:
    """Escape LIKE wildcards so a search for '%' matches a literal '%'."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_CLIENT_PATTERNS = (
    (".windows.wa.", "Windows App (Windows)"),
    ("windowsapp", "Windows App (Windows)"),
    ("msrdc", "Remote Desktop client (Windows)"),
    ("macos", "Windows App (macOS)"),
    (".ios", "Windows App (iOS/iPadOS)"),
    ("android", "Windows App (Android)"),
    ("cpc.web", "Web client"),
    (".html", "Web client"),
    ("webclient", "Web client"),
    ("dellthin", "Dell thin client (Linux)"),
    ("igel", "IGEL thin client (Linux)"),
    ("linux", "Linux client"),
)


def client_label(client_type: str) -> str:
    """A readable client family for a WVDConnections ClientType value."""
    value = (client_type or "").strip()
    if not value:
        return "Unknown"
    lowered = value.lower()
    if lowered in CLIENT_LABELS:
        return CLIENT_LABELS[lowered]
    for marker, label in _CLIENT_PATTERNS:
        if marker in lowered:
            return label
    return value


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version or ""))


def _pool_scope(database: Any, filters: AvdFilters) -> tuple[str, ...] | None:
    """The host pool ids the filters select, or None for "all"."""
    if not filters.host_pools and not filters.subscriptions:
        return None
    pools = set(filters.host_pools)
    if filters.subscriptions:
        inventory = store.load_inventory(database, [avd.KIND_HOST_POOL])
        in_subscriptions = {
            item["resourceId"]
            for item in inventory.get(avd.KIND_HOST_POOL, [])
            if item.get("subscriptionId") in filters.subscriptions
        }
        # Pools seen only in history (deleted since) still match by the
        # subscription in their id.
        in_subscriptions |= {
            pool for pool in filters.host_pools if pool.split("/")[2:3] and pool.split("/")[2] in filters.subscriptions
        }
        pools = (pools & in_subscriptions) if pools else in_subscriptions
    return tuple(sorted(pools))


def _where(filters: AvdFilters, pools: tuple[str, ...] | None, time_column: str, pool_column: str = "host_pool_id") -> tuple[str, list[Any]]:
    clauses = [f"{time_column} >= ?", f"{time_column} < ?"]
    params: list[Any] = [filters.start, filters.end]
    if pools is not None:
        if not pools:
            clauses.append("FALSE")
        else:
            clauses.append(f"{pool_column} IN ({', '.join('?' for _ in pools)})")
            params.extend(pools)
    return " AND ".join(clauses), params


def _bucket_sql(column: str, seconds: int) -> str:
    """UTC bucket start, independent of the session time zone."""
    return f"to_timestamp(floor(epoch({column}) / {seconds}) * {seconds})"


def _query(database: Any, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    with database.connect(read_only=True) as db:
        return db.execute(sql, list(params)).fetchall()


def _pool_names(database: Any) -> dict[str, dict[str, Any]]:
    inventory = store.load_inventory(database, [avd.KIND_HOST_POOL])
    return {item["resourceId"]: item for item in inventory.get(avd.KIND_HOST_POOL, [])}


def _pool_label(pools: Mapping[str, Mapping[str, Any]], pool_id: str) -> str:
    item = pools.get(pool_id)
    if item and item.get("name"):
        return str(item["name"])
    return avd.resource_name(pool_id) or "Unknown host pool"


def _not_collected(filters: AvdFilters, message: str) -> dict[str, Any]:
    return {"status": "not_collected", "filters": filters.as_dict(), "message": message}


_NO_DATA = (
    "No Azure Virtual Desktop data has been collected yet. The flux-avd job runs every 2 hours; "
    "see Health & coverage for workspace access and diagnostics."
)


def _has_connections(database: Any) -> bool:
    try:
        rows = _query(database, "SELECT 1 FROM avd_connections LIMIT 1")
    except duckdb.CatalogException:
        return False
    return bool(rows)


# ---------------------------------------------------------------- meta


def build_meta(database: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Filter options and collection status for the page header."""
    inventory = store.load_inventory(
        database, [avd.KIND_HOST_POOL, avd.KIND_SESSION_HOST, avd.KIND_SCALING_PLAN, avd.KIND_LOG_WORKSPACE]
    )
    pools = inventory.get(avd.KIND_HOST_POOL, [])
    hosts = inventory.get(avd.KIND_SESSION_HOST, [])
    host_counts: dict[str, int] = {}
    for host in hosts:
        host_counts[host.get("hostPoolId", "")] = host_counts.get(host.get("hostPoolId", ""), 0) + 1
    subscriptions = sorted({item.get("subscriptionId", "") for item in pools if item.get("subscriptionId")})
    last_run = None
    try:
        row = _query(
            database,
            """
            SELECT status, started_at, completed_at, message FROM telemetry_runs
            WHERE source = ? ORDER BY started_at DESC LIMIT 1
            """,
            [avd.SOURCE],
        )
        if row:
            status, started, completed, message = row[0]
            last_run = {"status": status, "startedAt": avd.iso(started), "completedAt": avd.iso(completed), "message": message or ""}
    except duckdb.CatalogException:
        pass
    data_range = None
    try:
        row = _query(database, "SELECT min(started_at), max(started_at), count(*) FROM avd_connections")
        if row and row[0][2]:
            data_range = {"first": avd.iso(row[0][0]), "last": avd.iso(row[0][1]), "connections": int(row[0][2])}
    except duckdb.CatalogException:
        pass
    streams = store.stream_status(database)
    workspace_names = {item["resourceId"]: item.get("name") or avd.resource_name(item["resourceId"]) for item in inventory.get(avd.KIND_LOG_WORKSPACE, [])}
    forbidden = sorted(
        {workspace_names.get(item["workspaceId"], avd.resource_name(item["workspaceId"])) for item in streams if item.get("lastStatus") == "forbidden"}
    )
    inventory_run = store.latest_inventory_run(database)
    return {
        "status": "ok" if data_range or pools else "not_collected",
        "hostPools": sorted(
            (
                {
                    "id": item["resourceId"],
                    "name": item.get("name") or avd.resource_name(item["resourceId"]),
                    "subscriptionId": item.get("subscriptionId", ""),
                    "location": item.get("location", ""),
                    "hostPoolType": item.get("hostPoolType", ""),
                    "sessionHosts": host_counts.get(item["resourceId"], 0),
                }
                for item in pools
            ),
            key=lambda item: item["name"].lower(),
        ),
        "subscriptions": subscriptions,
        "collection": {
            "lastRun": last_run,
            "inventoryCollectedAt": inventory_run["collectedAt"] if inventory_run else None,
            "dataRange": data_range,
            "forbiddenWorkspaces": forbidden,
            "schedule": "Every 2 hours at :30 UTC; visible after the next snapshot publication.",
        },
        "message": "" if data_range or pools else _NO_DATA,
    }


# ---------------------------------------------------------------- shared aggregates


def _connection_summary(database: Any, filters: AvdFilters, pools: tuple[str, ...] | None) -> dict[str, Any]:
    where, params = _where(filters, pools, "started_at")
    row = _query(
        database,
        f"""
        SELECT count(*),
               count(*) FILTER (WHERE outcome = 'succeeded'),
               count(*) FILTER (WHERE outcome = 'failed'),
               count(*) FILTER (WHERE outcome = 'in_progress'),
               count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
               quantile_cont(time_to_connect_ms, 0.5),
               quantile_cont(time_to_connect_ms, 0.95),
               quantile_cont(logon_ms, 0.5),
               quantile_cont(rtt_p50_ms, 0.5),
               count(*) FILTER (WHERE shortpath),
               count(*) FILTER (WHERE outcome = 'succeeded' AND shortpath IS NOT NULL),
               sum(session_seconds) / 3600.0,
               count(DISTINCT user_name) FILTER (WHERE outcome = 'failed' AND user_name <> ''),
               count(*) FILTER (WHERE new_session),
               quantile_cont(time_to_connect_ms, 0.5) FILTER (WHERE new_session),
               quantile_cont(group_policy_ms, 0.5)
        FROM avd_connections WHERE {where}
        """,
        params,
    )[0]
    total, succeeded, failed, in_progress = (int(row[i] or 0) for i in range(4))
    return {
        "connections": total,
        "succeeded": succeeded,
        "failed": failed,
        "inProgress": in_progress,
        "successRate": _rate(succeeded, succeeded + failed),
        "users": int(row[4] or 0),
        "timeToConnectP50Ms": _round(row[5], 0),
        "timeToConnectP95Ms": _round(row[6], 0),
        "logonP50Ms": _round(row[7], 0),
        "rttP50Ms": _round(row[8], 0),
        "shortpathShare": _rate(row[9], row[10]),
        "sessionHours": _round(row[11], 1),
        "usersWithFailures": int(row[12] or 0),
        "newSessions": int(row[13] or 0),
        "timeToConnectNewP50Ms": _round(row[14], 0),
        "groupPolicyP50Ms": _round(row[15], 0),
    }


def _trend(database: Any, filters: AvdFilters, pools: tuple[str, ...] | None) -> list[dict[str, Any]]:
    where, params = _where(filters, pools, "started_at")
    bucket = _bucket_sql("started_at", filters.bucket_seconds)
    rows = _query(
        database,
        f"""
        SELECT {bucket} AS bucket, count(*),
               count(*) FILTER (WHERE outcome = 'succeeded'),
               count(*) FILTER (WHERE outcome = 'failed'),
               count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
               quantile_cont(time_to_connect_ms, 0.5),
               quantile_cont(time_to_connect_ms, 0.95),
               quantile_cont(logon_ms, 0.5),
               quantile_cont(rtt_p50_ms, 0.5)
        FROM avd_connections WHERE {where}
        GROUP BY 1 ORDER BY 1
        """,
        params,
    )
    return [
        {
            "bucket": avd.iso(row[0]),
            "connections": int(row[1] or 0),
            "succeeded": int(row[2] or 0),
            "failed": int(row[3] or 0),
            "successRate": _rate(row[2], int(row[2] or 0) + int(row[3] or 0)),
            "users": int(row[4] or 0),
            "timeToConnectP50Ms": _round(row[5], 0),
            "timeToConnectP95Ms": _round(row[6], 0),
            "logonP50Ms": _round(row[7], 0),
            "rttP50Ms": _round(row[8], 0),
        }
        for row in rows
    ]


def _per_pool(database: Any, filters: AvdFilters, pools: tuple[str, ...] | None) -> dict[str, dict[str, Any]]:
    where, params = _where(filters, pools, "started_at")
    rows = _query(
        database,
        f"""
        SELECT host_pool_id, count(*),
               count(*) FILTER (WHERE outcome = 'succeeded'),
               count(*) FILTER (WHERE outcome = 'failed'),
               count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
               count(DISTINCT user_name) FILTER (WHERE outcome = 'failed' AND user_name <> ''),
               quantile_cont(time_to_connect_ms, 0.5),
               quantile_cont(time_to_connect_ms, 0.95),
               quantile_cont(logon_ms, 0.5),
               quantile_cont(profile_load_ms, 0.5),
               quantile_cont(shell_ready_ms, 0.5),
               quantile_cont(rtt_p50_ms, 0.5),
               quantile_cont(rtt_p95_ms, 0.95),
               quantile_cont(bandwidth_p50_kbps, 0.5),
               quantile_cont(time_to_first_frame_ms, 0.5),
               count(*) FILTER (WHERE shortpath),
               sum(session_seconds) / 3600.0,
               max(started_at),
               quantile_cont(group_policy_ms, 0.5),
               count(*) FILTER (WHERE new_session)
        FROM avd_connections WHERE {where}
        GROUP BY 1
        """,
        params,
    )
    result = {}
    for row in rows:
        succeeded, failed = int(row[2] or 0), int(row[3] or 0)
        result[row[0] or ""] = {
            "connections": int(row[1] or 0),
            "succeeded": succeeded,
            "failed": failed,
            "successRate": _rate(succeeded, succeeded + failed),
            "users": int(row[4] or 0),
            "usersWithFailures": int(row[5] or 0),
            "timeToConnectP50Ms": _round(row[6], 0),
            "timeToConnectP95Ms": _round(row[7], 0),
            "logonP50Ms": _round(row[8], 0),
            "profileLoadP50Ms": _round(row[9], 0),
            "shellReadyP50Ms": _round(row[10], 0),
            "rttP50Ms": _round(row[11], 0),
            "rttP95Ms": _round(row[12], 0),
            "bandwidthP50Kbps": _round(row[13], 0),
            "firstFrameP50Ms": _round(row[14], 0),
            "shortpathShare": _rate(row[15], row[1]),
            "sessionHours": _round(row[16], 1),
            "lastConnection": avd.iso(row[17]),
            "groupPolicyP50Ms": _round(row[18], 0),
            "newSessions": int(row[19] or 0),
        }
    return result


def _grouped(database: Any, filters: AvdFilters, pools: tuple[str, ...] | None, column: str, *, limit: int = 20, extra_where: str = "") -> list[dict[str, Any]]:
    where, params = _where(filters, pools, "started_at")
    rows = _query(
        database,
        f"""
        SELECT coalesce(nullif({column}, ''), '(none)') AS key, count(*),
               count(*) FILTER (WHERE outcome = 'succeeded'),
               count(*) FILTER (WHERE outcome = 'failed'),
               count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
               quantile_cont(time_to_connect_ms, 0.5),
               quantile_cont(rtt_p50_ms, 0.5),
               quantile_cont(rtt_p95_ms, 0.95)
        FROM avd_connections WHERE {where} {extra_where}
        GROUP BY 1 ORDER BY 2 DESC LIMIT {int(limit)}
        """,
        params,
    )
    return [
        {
            "key": row[0],
            "connections": int(row[1] or 0),
            "succeeded": int(row[2] or 0),
            "failed": int(row[3] or 0),
            "successRate": _rate(row[2], int(row[2] or 0) + int(row[3] or 0)),
            "users": int(row[4] or 0),
            "timeToConnectP50Ms": _round(row[5], 0),
            "rttP50Ms": _round(row[6], 0),
            "rttP95Ms": _round(row[7], 0),
        }
        for row in rows
    ]


def _host_state(database: Any, pools: tuple[str, ...] | None) -> dict[str, Any]:
    inventory = store.load_inventory(database, [avd.KIND_SESSION_HOST])
    hosts = [
        item for item in inventory.get(avd.KIND_SESSION_HOST, [])
        if pools is None or item.get("hostPoolId") in pools
    ]
    counts = {"total": len(hosts), "available": 0, "unavailable": 0, "shutdown": 0, "other": 0, "drain": 0, "sessions": 0}
    for item in hosts:
        status = (item.get("status") or "").lower()
        if status == "available":
            counts["available"] += 1
        elif status == "unavailable":
            counts["unavailable"] += 1
        elif status == "shutdown":
            counts["shutdown"] += 1
        else:
            counts["other"] += 1
        if item.get("allowNewSession") is False:
            counts["drain"] += 1
        counts["sessions"] += int(item.get("sessions") or 0)
    return counts


def _concurrency(database: Any, filters: AvdFilters, pools: tuple[str, ...] | None) -> dict[str, Any]:
    where, params = _where(filters, pools, "hour")
    rows = _query(
        database,
        f"""
        SELECT hour, sum(max_active_sessions), sum(max_inactive_sessions),
               count(DISTINCT session_host_name) FILTER (WHERE available_samples > 0),
               count(DISTINCT session_host_name)
        FROM avd_host_health_hourly WHERE {where}
        GROUP BY 1 ORDER BY 1
        """,
        params,
    )
    series = [
        {
            "hour": avd.iso(row[0]),
            "activeSessions": int(row[1] or 0),
            "disconnectedSessions": int(row[2] or 0),
            "hostsAvailable": int(row[3] or 0),
            "hostsReporting": int(row[4] or 0),
        }
        for row in rows
    ]
    peak = max(series, key=lambda item: item["activeSessions"], default=None)
    return {
        "series": series,
        "peakActiveSessions": peak["activeSessions"] if peak else None,
        "peakAt": peak["hour"] if peak else None,
        "latestActiveSessions": series[-1]["activeSessions"] if series else None,
        "latestHour": series[-1]["hour"] if series else None,
        "demand": demand_profile(series),
    }


def _percentile(values: list[int], percent: float) -> int | None:
    """Nearest-rank percentile of already-sorted values."""
    if not values:
        return None
    rank = max(1, min(len(values), int(math.ceil(percent / 100.0 * len(values)))))
    return values[rank - 1]


LICENCE_STEPS = (200, 250, 300, 350, 400, 500)


def _utc_day(value: Any) -> str:
    """The UTC calendar day of an ISO hour, in any zone; the raw prefix as a fallback."""
    text = str(value or "")
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10]
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.date().isoformat()


def demand_profile(series: list[dict[str, Any]]) -> dict[str, Any]:
    """What a per-concurrent-user licence would have to cover.

    Each point is one hour's maximum. ``total`` is active plus disconnected:
    a disconnected session still holds its desktop until sign-out, so a
    product that licenses occupied desktops has to be sized on it, not on
    active sessions. The licence curve counts the hours a cap would have
    been exceeded, per 30 days, for both measures.
    """
    if not series:
        return {"measures": {}, "dailyPeaks": {}, "licenceCurve": [], "hours": 0, "days": 0}
    active = [_safe_session_count(point.get("activeSessions")) for point in series]
    disconnected = [_safe_session_count(point.get("disconnectedSessions")) for point in series]
    total = [a + d for a, d in zip(active, disconnected)]

    def stats(values: list[int]) -> dict[str, float | int | None]:
        ordered = sorted(values)
        return {
            "peak": ordered[-1],
            "p99": _percentile(ordered, 99),
            "p95": _percentile(ordered, 95),
            "p90": _percentile(ordered, 90),
            "median": _percentile(ordered, 50),
            "mean": round(sum(ordered) / len(ordered), 1),
        }

    by_day: dict[str, int] = defaultdict(int)
    for point in series:
        # Billing days are UTC; the hour arrives as an ISO string in the
        # session's zone, so slicing the date off it split a 30-day window
        # into 31 local dates and scaled every per-30-day figure by 30/31.
        day = _utc_day(point["hour"])
        by_day[day] = max(by_day[day], _safe_session_count(point.get("activeSessions")))
    weekday, weekend = [], []
    for day, value in by_day.items():
        try:
            (weekend if datetime.fromisoformat(day).weekday() >= 5 else weekday).append(value)
        except ValueError:
            weekday.append(value)
    # Hours over a cap scale by measured hours: a rolling 30 x 24 h window
    # touches 31 UTC dates, so dividing by the date count understated every
    # per-30-day hour figure by 30/31. Days over a cap are a share of the
    # dates seen, so they scale by the date count.
    hour_scale = 30.0 * 24 / max(1, len(series))
    day_scale = 30.0 / max(1, len(by_day))
    measures = {"active": stats(active), "disconnected": stats(disconnected), "total": stats(total)}
    steps = sorted(
        {
            *LICENCE_STEPS,
            measures["active"]["p95"], measures["active"]["peak"], measures["total"]["p95"], measures["total"]["peak"],
        }
        - {None}
    )
    curve = [
        {
            "licences": int(step),
            "hoursOverActive": round(sum(1 for value in active if value > step) * hour_scale, 1),
            "hoursOverTotal": round(sum(1 for value in total if value > step) * hour_scale, 1),
            "daysOverActive": round(sum(1 for value in by_day.values() if value > step) * day_scale, 1),
            "label": (
                "peak active" if step == measures["active"]["peak"]
                else "p95 active" if step == measures["active"]["p95"]
                else "peak occupied" if step == measures["total"]["peak"]
                else "p95 occupied" if step == measures["total"]["p95"]
                else ""
            ),
        }
        for step in steps
    ]
    return {
        "measures": measures,
        "dailyPeaks": {
            "weekdayMedian": _percentile(sorted(weekday), 50),
            "weekdayMax": max(weekday) if weekday else None,
            "weekendMedian": _percentile(sorted(weekend), 50),
            "weekendMax": max(weekend) if weekend else None,
        },
        "licenceCurve": curve,
        "hours": len(series),
        "days": len(by_day),
    }


# ---------------------------------------------------------------- tabs


def build_overview(database: Any, filters: AvdFilters) -> dict[str, Any]:
    if not _has_connections(database):
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    names = _pool_names(database)
    summary = _connection_summary(database, filters, pools)
    per_pool = _per_pool(database, filters, pools)
    concurrency = _concurrency(database, filters, pools)
    where, params = _where(filters, pools, "occurred_at")
    errors = _query(database, f"SELECT count(*), count(DISTINCT user_name) FILTER (WHERE user_name <> '') FROM avd_errors WHERE {where}", params)[0]
    top_errors = build_errors(database, filters, pools=pools, limit=5)["byCode"]
    inventory_pools = [item for item in names.values() if pools is None or item["resourceId"] in pools]
    pool_rows = []
    for pool_id in sorted(set(per_pool) | {item["resourceId"] for item in inventory_pools}, key=lambda value: _pool_label(names, value).lower()):
        item = names.get(pool_id, {})
        pool_rows.append(
            {
                "id": pool_id,
                "name": _pool_label(names, pool_id),
                "hostPoolType": item.get("hostPoolType", ""),
                "loadBalancerType": item.get("loadBalancerType", ""),
                "maxSessionLimit": item.get("maxSessionLimit"),
                "location": item.get("location", ""),
                **per_pool.get(pool_id, {"connections": 0}),
            }
        )
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": {
            **summary,
            "errors": int(errors[0] or 0),
            "usersWithErrors": int(errors[1] or 0),
            "hostPools": len(inventory_pools),
            "sessionHosts": _host_state(database, pools),
            "peakActiveSessions": concurrency["peakActiveSessions"],
            "peakAt": concurrency["peakAt"],
            "latestActiveSessions": concurrency["latestActiveSessions"],
        },
        "trend": _trend(database, filters, pools),
        "hostPools": pool_rows,
        "topErrors": top_errors,
    }


def build_reliability(database: Any, filters: AvdFilters) -> dict[str, Any]:
    if not _has_connections(database):
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    names = _pool_names(database)
    per_pool = _per_pool(database, filters, pools)
    where, params = _where(filters, pools, "started_at")
    reasons = _query(
        database,
        f"""
        SELECT coalesce(nullif(first_error_symbolic, ''), '(no error recorded)'), count(*),
               count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
               bool_or(coalesce(first_error_service, FALSE))
        FROM avd_connections WHERE {where} AND outcome = 'failed'
        GROUP BY 1 ORDER BY 2 DESC LIMIT 25
        """,
        params,
    )
    disconnects = _query(
        database,
        f"""
        SELECT coalesce(nullif(disconnect_symbolic, ''), '(not reported)'), count(*)
        FROM avd_connections WHERE {where} AND outcome = 'succeeded'
        GROUP BY 1 ORDER BY 2 DESC LIMIT 15
        """,
        params,
    )
    failing_users = _query(
        database,
        f"""
        SELECT user_name, count(*) FILTER (WHERE outcome = 'failed'), count(*),
               arg_max(first_error_symbolic, started_at) FILTER (WHERE outcome = 'failed'),
               max(started_at) FILTER (WHERE outcome = 'failed')
        FROM avd_connections WHERE {where} AND user_name <> ''
        GROUP BY 1 HAVING count(*) FILTER (WHERE outcome = 'failed') > 0
        ORDER BY 2 DESC, 1 LIMIT 25
        """,
        params,
    )
    by_client = _grouped(database, filters, pools, "client_type")
    for row in by_client:
        row["label"] = client_label(row["key"])
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": _connection_summary(database, filters, pools),
        "trend": _trend(database, filters, pools),
        "byHostPool": sorted(
            ({"id": pool_id, "name": _pool_label(names, pool_id), **values} for pool_id, values in per_pool.items()),
            key=lambda item: (item["successRate"] if item["successRate"] is not None else 101, -item["connections"]),
        ),
        "byClient": by_client,
        "byGatewayRegion": _grouped(database, filters, pools, "gateway_region"),
        "failureReasons": [
            {"reason": row[0], "connections": int(row[1] or 0), "users": int(row[2] or 0), "serviceError": bool(row[3])}
            for row in reasons
        ],
        "disconnectReasons": [{"reason": row[0], "connections": int(row[1] or 0)} for row in disconnects],
        "topFailingUsers": [
            {
                "user": row[0],
                "failed": int(row[1] or 0),
                "connections": int(row[2] or 0),
                "successRate": _rate(int(row[2] or 0) - int(row[1] or 0), row[2]),
                "lastError": row[3] or "",
                "lastFailure": avd.iso(row[4]),
            }
            for row in failing_users
        ],
    }


def build_errors(database: Any, filters: AvdFilters, *, pools: tuple[str, ...] | None | str = "resolve", limit: int = 50) -> dict[str, Any]:
    try:
        _query(database, "SELECT 1 FROM avd_errors LIMIT 1")
    except duckdb.CatalogException:
        return _not_collected(filters, _NO_DATA)
    if pools == "resolve":
        pools = _pool_scope(database, filters)
    names = _pool_names(database)
    where, params = _where(filters, pools, "occurred_at")  # type: ignore[arg-type]
    by_code = _query(
        database,
        f"""
        SELECT coalesce(nullif(code_symbolic, ''), '(unknown)'), any_value(code), count(*),
               count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
               count(DISTINCT host_pool_id) FILTER (WHERE host_pool_id <> ''),
               bool_or(service_error), mode(activity_type), mode(source),
               arg_max(message, occurred_at), max(occurred_at), min(occurred_at)
        FROM avd_errors WHERE {where}
        GROUP BY 1 ORDER BY 3 DESC LIMIT {int(limit)}
        """,
        params,
    )
    by_activity = _query(
        database,
        f"SELECT coalesce(nullif(activity_type, ''), '(unknown)'), count(*) FROM avd_errors WHERE {where} GROUP BY 1 ORDER BY 2 DESC",
        params,
    )
    top_codes = [row[0] for row in by_code[:6]]
    bucket = _bucket_sql("occurred_at", filters.bucket_seconds)
    trend_rows = _query(
        database,
        f"""
        SELECT {bucket}, coalesce(nullif(code_symbolic, ''), '(unknown)'), count(*)
        FROM avd_errors WHERE {where} GROUP BY 1, 2 ORDER BY 1
        """,
        params,
    )
    trend: dict[str, dict[str, Any]] = {}
    for moment, code, count in trend_rows:
        key = avd.iso(moment)
        entry = trend.setdefault(key, {"bucket": key, "total": 0})
        label = code if code in top_codes else "Other"
        entry[label] = entry.get(label, 0) + int(count or 0)
        entry["total"] += int(count or 0)
    recent = _query(
        database,
        f"""
        SELECT occurred_at, user_name, host_pool_id, activity_type, source, code_symbolic, code,
               message, service_error, correlation_id, operation
        FROM avd_errors WHERE {where}
        ORDER BY occurred_at DESC LIMIT {RECENT_ERROR_LIMIT}
        """,
        params,
    )
    total = _query(database, f"SELECT count(*), count(DISTINCT user_name) FILTER (WHERE user_name <> '') FROM avd_errors WHERE {where}", params)[0]
    by_code_rows = [
        {
            "codeSymbolic": row[0],
            "code": row[1] or "",
            "count": int(row[2] or 0),
            "users": int(row[3] or 0),
            "hostPools": int(row[4] or 0),
            "serviceError": bool(row[5]),
            "activityType": row[6] or "",
            "source": row[7] or "",
            "message": row[8] or "",
            "lastSeen": avd.iso(row[9]),
            "firstSeen": avd.iso(row[10]),
            "guidance": avd_guidance.guide(row[0], row[7] or "", bool(row[5])),
        }
        for row in by_code
    ]
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": {"errors": int(total[0] or 0), "users": int(total[1] or 0), "codes": len(by_code)},
        "byCode": by_code_rows,
        # Over the listed codes (the top ``limit``); the Diagnostics tab lists them all.
        "byCategory": avd_guidance.category_summary(by_code_rows),
        "byActivity": [{"activityType": row[0], "count": int(row[1] or 0)} for row in by_activity],
        "trendCodes": top_codes,
        "trend": list(trend.values()),
        "recent": [
            {
                "occurredAt": avd.iso(row[0]),
                "user": row[1] or "",
                "hostPoolId": row[2] or "",
                "hostPool": _pool_label(names, row[2]) if row[2] else "",
                "activityType": row[3] or "",
                "source": row[4] or "",
                "codeSymbolic": row[5] or "",
                "code": row[6] or "",
                "message": row[7] or "",
                "serviceError": bool(row[8]),
                "correlationId": row[9] or "",
                "operation": row[10] or "",
            }
            for row in recent
        ],
    }


_TTC_BANDS = (
    ("Under 5 s", 0, 5000),
    ("5–10 s", 5000, 10000),
    ("10–20 s", 10000, 20000),
    ("20–30 s", 20000, 30000),
    ("30–60 s", 30000, 60000),
    ("Over 60 s", 60000, None),
)


def build_performance(database: Any, filters: AvdFilters) -> dict[str, Any]:
    if not _has_connections(database):
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    names = _pool_names(database)
    where, params = _where(filters, pools, "started_at")
    bands = []
    for label, low, high in _TTC_BANDS:
        clause = "time_to_connect_ms >= ?" + (" AND time_to_connect_ms < ?" if high is not None else "")
        values = [low] + ([high] if high is not None else [])
        count = _query(database, f"SELECT count(*) FROM avd_connections WHERE {where} AND {clause}", params + values)[0][0]
        bands.append({"band": label, "connections": int(count or 0)})
    logon = _query(
        database,
        f"""
        SELECT quantile_cont(time_to_connect_ms, 0.5), quantile_cont(time_to_first_frame_ms, 0.5),
               quantile_cont(logon_ms, 0.5), quantile_cont(profile_load_ms, 0.5),
               quantile_cont(shell_ready_ms, 0.5), quantile_cont(credential_prompt_ms, 0.5),
               quantile_cont(logon_ms, 0.95), quantile_cont(profile_load_ms, 0.95),
               count(logon_ms), count(profile_load_ms), count(shell_ready_ms),
               quantile_cont(group_policy_ms, 0.5), quantile_cont(group_policy_ms, 0.95)
        FROM avd_connections WHERE {where}
        """,
        params,
    )[0]
    transport = _query(
        database,
        f"""
        SELECT CASE
                 WHEN udp_type ILIKE '%relayed%' THEN 'UDP via TURN relay'
                 WHEN udp_type <> '' OR transport_type ILIKE 'shortpath%' THEN 'UDP Shortpath (direct)'
                 WHEN transport_type ILIKE '%turn%' THEN 'TURN relay'
                 WHEN transport_type ILIKE 'multipath%' THEN 'Multipath'
                 WHEN transport_type <> '' THEN 'TCP (gateway WebSocket)'
                 ELSE 'Unknown'
               END AS transport,
               count(*), quantile_cont(rtt_p50_ms, 0.5), quantile_cont(rtt_p95_ms, 0.95),
               count(*) FILTER (WHERE outcome = 'failed')
        FROM avd_connections WHERE {where} AND outcome <> 'in_progress'
        GROUP BY 1 ORDER BY 2 DESC
        """,
        params,
    )
    per_pool = _per_pool(database, filters, pools)
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": _connection_summary(database, filters, pools),
        "trend": _trend(database, filters, pools),
        "timeToConnectBands": bands,
        "logon": {
            "timeToConnectP50Ms": _round(logon[0], 0),
            "firstFrameP50Ms": _round(logon[1], 0),
            "logonP50Ms": _round(logon[2], 0),
            "profileLoadP50Ms": _round(logon[3], 0),
            "shellReadyP50Ms": _round(logon[4], 0),
            "credentialPromptP50Ms": _round(logon[5], 0),
            "logonP95Ms": _round(logon[6], 0),
            "profileLoadP95Ms": _round(logon[7], 0),
            "logonSamples": int(logon[8] or 0),
            "profileSamples": int(logon[9] or 0),
            "shellSamples": int(logon[10] or 0),
            "groupPolicyP50Ms": _round(logon[11], 0),
            "groupPolicyP95Ms": _round(logon[12], 0),
        },
        "transport": [
            {
                "transport": row[0],
                "connections": int(row[1] or 0),
                "rttP50Ms": _round(row[2], 0),
                "rttP95Ms": _round(row[3], 0),
                "failed": int(row[4] or 0),
            }
            for row in transport
        ],
        "byHostPool": sorted(
            ({"id": pool_id, "name": _pool_label(names, pool_id), **values} for pool_id, values in per_pool.items()),
            key=lambda item: -(item["timeToConnectP50Ms"] or 0),
        ),
        "byGatewayRegion": _grouped(database, filters, pools, "gateway_region"),
    }


def _telemetry_by_vm(database: Any, vm_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    ids = sorted({item for item in vm_ids if item})
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    result: dict[str, dict[str, Any]] = {}
    try:
        rows = _query(
            database,
            f"""
            SELECT lower(resource_id), metric, average, p95, maximum, coverage_percent, window_end
            FROM telemetry_metric_summaries_current
            WHERE lower(resource_id) IN ({placeholders})
              AND metric IN ('Percentage CPU', 'Memory Used Percentage')
            """,
            ids,
        )
    except duckdb.CatalogException:
        rows = []
    for vm_id, metric, average, p95, maximum, coverage, window_end in rows:
        key = "cpu" if metric == "Percentage CPU" else "memory"
        result.setdefault(vm_id, {})[key] = {
            "average": _round(average), "p95": _round(p95), "maximum": _round(maximum),
            "coveragePercent": _round(coverage), "windowEnd": avd.iso(window_end),
        }
    try:
        vms = _query(
            database,
            f"""
            SELECT lower(resource_id), sku, json_extract_string(raw_json, '$.powerState'), region
            FROM resources_current WHERE lower(resource_id) IN ({placeholders})
            """,
            ids,
        )
    except duckdb.CatalogException:
        vms = []
    for vm_id, sku, power, region in vms:
        entry = result.setdefault(vm_id, {})
        entry["vmSize"] = sku or ""
        entry["powerState"] = (power or "").replace("PowerState/", "")
        entry["region"] = region or ""
    return result


def build_session_hosts(database: Any, filters: AvdFilters) -> dict[str, Any]:
    inventory = store.load_inventory(database, [avd.KIND_HOST_POOL, avd.KIND_SESSION_HOST])
    if not inventory.get(avd.KIND_SESSION_HOST):
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    names = {item["resourceId"]: item for item in inventory.get(avd.KIND_HOST_POOL, [])}
    hosts = [item for item in inventory[avd.KIND_SESSION_HOST] if pools is None or item.get("hostPoolId") in pools]
    where, params = _where(filters, pools, "hour")
    health = {
        (row[0], row[1]): row
        for row in _query(
            database,
            f"""
            SELECT host_pool_id, session_host_name, count(*), sum(samples), sum(available_samples),
                   count(*) FILTER (WHERE unavailable_samples > 0),
                   max(max_active_sessions), avg(max_active_sessions),
                   count(*) FILTER (WHERE failed_check_samples > 0),
                   arg_max(failed_checks_json, hour) FILTER (WHERE failed_check_samples > 0),
                   max(hour)
            FROM avd_host_health_hourly WHERE {where}
            GROUP BY 1, 2
            """,
            params,
        )
    }
    where_c, params_c = _where(filters, pools, "started_at")
    connections = {
        (row[0], row[1]): row
        for row in _query(
            database,
            f"""
            SELECT host_pool_id, session_host_name, count(*), count(*) FILTER (WHERE outcome = 'failed'),
                   count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
                   quantile_cont(logon_ms, 0.5), quantile_cont(profile_load_ms, 0.5)
            FROM avd_connections WHERE {where_c}
            GROUP BY 1, 2
            """,
            params_c,
        )
    }
    vm_ids = [item.get("vmResourceId", "") for item in hosts]
    perf: dict[str, tuple[Any, ...]] = {}
    if vm_ids:
        placeholders = ", ".join("?" for _ in vm_ids)
        try:
            for row in _query(
                database,
                f"""
                SELECT vm_resource_id, avg(cpu_avg), quantile_cont(cpu_avg, 0.95), max(cpu_max),
                       min(available_mb_min), quantile_cont(input_delay_p95_ms, 0.95), count(DISTINCT hour)
                FROM avd_host_perf_hourly
                WHERE hour >= ? AND hour < ? AND vm_resource_id IN ({placeholders})
                GROUP BY 1
                """,
                [filters.start, filters.end, *vm_ids],
            ):
                perf[row[0]] = row
        except duckdb.CatalogException:
            perf = {}
    telemetry = _telemetry_by_vm(database, vm_ids)
    rows = []
    agent_versions: dict[str, int] = {}
    for item in hosts:
        pool_id = item.get("hostPoolId", "")
        short = item.get("shortName") or avd.short_host_name(item.get("name"))
        h = health.get((pool_id, short))
        c = connections.get((pool_id, short))
        p = perf.get(item.get("vmResourceId", ""))
        t = telemetry.get(item.get("vmResourceId", ""), {})
        version = item.get("agentVersion") or ""
        if version:
            agent_versions[version] = agent_versions.get(version, 0) + 1
        failed_checks = json.loads(h[9]) if h and h[9] else []
        rows.append(
            {
                "id": item["resourceId"],
                "name": short,
                "hostPoolId": pool_id,
                "hostPool": _pool_label(names, pool_id),
                "maxSessionLimit": names.get(pool_id, {}).get("maxSessionLimit"),
                "status": item.get("status", ""),
                "allowNewSession": item.get("allowNewSession"),
                "sessions": item.get("sessions", 0),
                "assignedUser": item.get("assignedUser", ""),
                "agentVersion": version,
                "osVersion": item.get("osVersion", ""),
                "updateState": item.get("updateState", ""),
                "lastHeartBeat": item.get("lastHeartBeat"),
                "failedHealthChecks": item.get("failedHealthChecks", []),
                "vmResourceId": item.get("vmResourceId", ""),
                "vmSize": t.get("vmSize", ""),
                "powerState": t.get("powerState", ""),
                "hoursReporting": int(h[2]) if h else 0,
                "availabilityPercent": _rate(h[4], h[3]) if h else None,
                "hoursUnavailable": int(h[5]) if h else 0,
                "peakSessions": int(h[6] or 0) if h else None,
                "averageSessions": _round(h[7]) if h else None,
                "hoursFailingChecks": int(h[8] or 0) if h else 0,
                "recentFailedChecks": failed_checks,
                "lastReportedHour": avd.iso(h[10]) if h else None,
                "connections": int(c[2] or 0) if c else 0,
                "failedConnections": int(c[3] or 0) if c else 0,
                "users": int(c[4] or 0) if c else 0,
                "logonP50Ms": _round(c[5], 0) if c else None,
                "profileLoadP50Ms": _round(c[6], 0) if c else None,
                "perfCounters": (
                    {
                        "cpuAverage": _round(p[1]), "cpuP95": _round(p[2]), "cpuMax": _round(p[3]),
                        "availableMbMin": _round(p[4], 0), "inputDelayP95Ms": _round(p[5], 0), "hours": int(p[6] or 0),
                    }
                    if p else None
                ),
                "vmTelemetry": {key: t[key] for key in ("cpu", "memory") if key in t} or None,
            }
        )
    latest_agent = max(agent_versions, key=version_key) if agent_versions else ""
    rows.sort(key=lambda row: (row["hostPool"].lower(), row["name"]))
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": {
            **_host_state(database, pools),
            "latestAgentVersion": latest_agent,
            "behindLatestAgent": sum(count for version, count in agent_versions.items() if version != latest_agent),
            "failingHealthChecks": sum(1 for row in rows if row["failedHealthChecks"]),
            "withPerfCounters": sum(1 for row in rows if row["perfCounters"]),
            "withVmTelemetry": sum(1 for row in rows if row["vmTelemetry"]),
        },
        "agentVersions": sorted(
            ({"version": version, "hosts": count, "latest": version == latest_agent} for version, count in agent_versions.items()),
            key=lambda item: version_key(item["version"]),
            reverse=True,
        ),
        "hosts": rows,
    }


def build_users(database: Any, filters: AvdFilters, *, search: str = "") -> dict[str, Any]:
    if not _has_connections(database):
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    names = _pool_names(database)
    where, params = _where(filters, pools, "started_at")
    term = (search or "").strip().lower()
    if term:
        where += r" AND user_name LIKE ? ESCAPE '\'"
        params.append(f"%{_escape_like(term)}%")
    rows = _query(
        database,
        f"""
        SELECT user_name, count(*),
               count(*) FILTER (WHERE outcome = 'succeeded'),
               count(*) FILTER (WHERE outcome = 'failed'),
               max(started_at), list(DISTINCT host_pool_id), count(DISTINCT session_host_name),
               list(DISTINCT client_type), quantile_cont(time_to_connect_ms, 0.5),
               quantile_cont(logon_ms, 0.5), quantile_cont(rtt_p50_ms, 0.5),
               sum(error_count), sum(session_seconds) / 3600.0,
               arg_max(first_error_symbolic, started_at) FILTER (WHERE outcome = 'failed')
        FROM avd_connections WHERE {where} AND user_name <> ''
        GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT {USER_LIMIT}
        """,
        params,
    )
    total = _query(database, f"SELECT count(DISTINCT user_name) FROM avd_connections WHERE {where} AND user_name <> ''", params)[0][0]
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "search": term,
        "total": int(total or 0),
        "limit": USER_LIMIT,
        "users": [
            {
                "user": row[0],
                "connections": int(row[1] or 0),
                "succeeded": int(row[2] or 0),
                "failed": int(row[3] or 0),
                "successRate": _rate(row[2], int(row[2] or 0) + int(row[3] or 0)),
                "lastConnection": avd.iso(row[4]),
                "hostPools": sorted(_pool_label(names, pool) for pool in (row[5] or []) if pool),
                "sessionHosts": int(row[6] or 0),
                "clients": sorted({client_label(value) for value in (row[7] or []) if value}),
                "timeToConnectP50Ms": _round(row[8], 0),
                "logonP50Ms": _round(row[9], 0),
                "rttP50Ms": _round(row[10], 0),
                "errors": int(row[11] or 0),
                "sessionHours": _round(row[12], 1),
                "lastFailure": row[13] or "",
            }
            for row in rows
        ],
    }


def build_user_detail(database: Any, filters: AvdFilters, user: str) -> dict[str, Any]:
    name = (user or "").strip().lower()
    if not name:
        return {"status": "invalid", "filters": filters.as_dict(), "message": "A user is required."}
    if not _has_connections(database):
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    names = _pool_names(database)
    where, params = _where(filters, pools, "started_at")
    connections = _query(
        database,
        f"""
        SELECT started_at, connected_at, completed_at, outcome, host_pool_id, session_host_name,
               client_type, client_version, client_os, transport_type, udp_type, gateway_region,
               time_to_connect_ms, logon_ms, profile_load_ms, shell_ready_ms, rtt_p50_ms,
               bandwidth_p50_kbps, first_error_symbolic, disconnect_symbolic, session_seconds,
               correlation_id, resource_alias, connection_type, group_policy_ms, new_session
        FROM avd_connections WHERE {where} AND user_name = ?
        ORDER BY started_at DESC LIMIT {TIMELINE_LIMIT}
        """,
        params + [name],
    )
    where_e, params_e = _where(filters, pools, "occurred_at")
    errors = _query(
        database,
        f"""
        SELECT occurred_at, code_symbolic, message, activity_type, source, service_error, correlation_id, host_pool_id
        FROM avd_errors WHERE {where_e} AND user_name = ?
        ORDER BY occurred_at DESC LIMIT {TIMELINE_LIMIT}
        """,
        params_e + [name],
    )
    items = [
        {
            "startedAt": avd.iso(row[0]),
            "connectedAt": avd.iso(row[1]),
            "completedAt": avd.iso(row[2]),
            "outcome": row[3],
            "hostPool": _pool_label(names, row[4]) if row[4] else "",
            "sessionHost": row[5] or "",
            "client": client_label(row[6] or ""),
            "clientVersion": row[7] or "",
            "clientOs": row[8] or "",
            "transport": row[9] or "",
            "udpType": row[10] or "",
            "gatewayRegion": row[11] or "",
            "timeToConnectMs": _round(row[12], 0),
            "logonMs": _round(row[13], 0),
            "profileLoadMs": _round(row[14], 0),
            "shellReadyMs": _round(row[15], 0),
            "rttP50Ms": _round(row[16], 0),
            "bandwidthP50Kbps": _round(row[17], 0),
            "firstError": row[18] or "",
            "disconnectReason": row[19] or "",
            "sessionSeconds": _round(row[20], 0),
            "correlationId": row[21] or "",
            "resource": row[22] or "",
            "connectionType": row[23] or "",
            "groupPolicyMs": _round(row[24], 0),
            "newSession": bool(row[25]),
        }
        for row in connections
    ]
    succeeded = sum(1 for item in items if item["outcome"] == avd.OUTCOME_SUCCEEDED)
    failed = sum(1 for item in items if item["outcome"] == avd.OUTCOME_FAILED)
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "user": name,
        "summary": {
            "connections": len(items),
            "succeeded": succeeded,
            "failed": failed,
            "successRate": _rate(succeeded, succeeded + failed),
            "errors": len(errors),
        },
        "connections": items,
        "errors": [
            {
                "occurredAt": avd.iso(row[0]),
                "codeSymbolic": row[1] or "",
                "message": row[2] or "",
                "activityType": row[3] or "",
                "source": row[4] or "",
                "serviceError": bool(row[5]),
                "correlationId": row[6] or "",
                "hostPool": _pool_label(names, row[7]) if row[7] else "",
            }
            for row in errors
        ],
    }


def build_utilization(database: Any, filters: AvdFilters) -> dict[str, Any]:
    try:
        has = _query(database, "SELECT 1 FROM avd_host_health_hourly LIMIT 1")
    except duckdb.CatalogException:
        has = []
    if not has:
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    names = _pool_names(database)
    concurrency = _concurrency(database, filters, pools)
    where, params = _where(filters, pools, "hour")
    heatmap = _query(
        database,
        f"""
        WITH hourly AS (
            SELECT hour, sum(max_active_sessions) AS active
            FROM avd_host_health_hourly WHERE {where} GROUP BY 1
        )
        SELECT dayofweek(hour), hour(hour), avg(active), max(active)
        FROM hourly GROUP BY 1, 2 ORDER BY 1, 2
        """,
        params,
    )
    per_pool = _query(
        database,
        f"""
        WITH hourly AS (
            SELECT host_pool_id, hour, sum(max_active_sessions) AS active,
                   count(DISTINCT session_host_name) FILTER (WHERE available_samples > 0) AS hosts
            FROM avd_host_health_hourly WHERE {where} GROUP BY 1, 2
        )
        SELECT host_pool_id, max(active), avg(active), arg_max(hosts, active), avg(hosts), max(hosts),
               count(*) FILTER (WHERE active = 0 AND hosts > 0), count(*) FILTER (WHERE hosts > 0)
        FROM hourly GROUP BY 1
        """,
        params,
    )
    pool_rows = []
    for row in per_pool:
        pool = names.get(row[0], {})
        limit = pool.get("maxSessionLimit")
        pooled = (pool.get("hostPoolType") or "").lower() == "pooled"
        hosts_at_peak = int(row[3] or 0)
        capacity_at_peak = hosts_at_peak * limit if pooled and limit and limit < 999999 else None
        pool_rows.append(
            {
                "id": row[0],
                "name": _pool_label(names, row[0]),
                "hostPoolType": pool.get("hostPoolType", ""),
                "maxSessionLimit": limit,
                "peakSessions": int(row[1] or 0),
                "averageSessions": _round(row[2]),
                "hostsAtPeak": hosts_at_peak,
                "averageHostsAvailable": _round(row[4]),
                "maxHostsAvailable": int(row[5] or 0),
                "peakOccupancyPercent": _rate(row[1], capacity_at_peak) if capacity_at_peak else None,
                "idleHostHours": int(row[6] or 0),
                "hostHours": int(row[7] or 0),
                "idleHourShare": _rate(row[6], row[7]),
            }
        )
    pool_rows.sort(key=lambda item: -item["peakSessions"])
    autoscale: list[dict[str, Any]] = []
    try:
        where_a, params_a = _where(filters, pools, "evaluated_at")
        rows = _query(
            database,
            f"""
            SELECT scaling_plan_id, host_pool_id, count(*),
                   count(*) FILTER (WHERE result_type <> 'Succeeded'),
                   avg(occupancy_percent), max(occupancy_percent), avg(active_hosts), avg(total_hosts),
                   avg(sessions), mode(phase), arg_max(reason, evaluated_at), max(evaluated_at),
                   avg(capacity_threshold_percent), avg(min_active_hosts_percent)
            FROM avd_autoscale_evaluations WHERE {where_a}
            GROUP BY 1, 2 ORDER BY 3 DESC
            """,
            params_a,
        )
        autoscale = [
            {
                "scalingPlanId": row[0],
                "scalingPlan": avd.resource_name(row[0]),
                "hostPoolId": row[1],
                "hostPool": _pool_label(names, row[1]),
                "evaluations": int(row[2] or 0),
                "failedEvaluations": int(row[3] or 0),
                "averageOccupancyPercent": _round(row[4]),
                "maxOccupancyPercent": _round(row[5]),
                "averageActiveHosts": _round(row[6]),
                "averageTotalHosts": _round(row[7]),
                "averageSessions": _round(row[8]),
                "commonPhase": row[9] or "",
                "lastReason": row[10] or "",
                "lastEvaluatedAt": avd.iso(row[11]),
                "capacityThresholdPercent": _round(row[12]),
                "minActiveHostsPercent": _round(row[13]),
            }
            for row in rows
        ]
    except duckdb.CatalogException:
        autoscale = []
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": {
            "peakActiveSessions": concurrency["peakActiveSessions"],
            "peakAt": concurrency["peakAt"],
            "latestActiveSessions": concurrency["latestActiveSessions"],
            "latestHour": concurrency["latestHour"],
        },
        "concurrency": concurrency["series"],
        "demand": concurrency["demand"],
        # DuckDB dayofweek: 0 = Sunday. Hours are UTC.
        "heatmap": [
            {"dayOfWeek": int(row[0]), "hour": int(row[1]), "averageSessions": _round(row[2]), "maxSessions": int(row[3] or 0)}
            for row in heatmap
        ],
        "hostPools": pool_rows,
        "autoscale": autoscale,
    }


def build_clients(database: Any, filters: AvdFilters) -> dict[str, Any]:
    if not _has_connections(database):
        return _not_collected(filters, _NO_DATA)
    pools = _pool_scope(database, filters)
    by_type = _grouped(database, filters, pools, "client_type", limit=30)
    for row in by_type:
        row["label"] = client_label(row["key"])
    where, params = _where(filters, pools, "started_at")
    versions = _query(
        database,
        f"""
        SELECT client_type, client_version, count(*), count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
               count(*) FILTER (WHERE outcome = 'succeeded'), count(*) FILTER (WHERE outcome = 'failed'),
               max(started_at)
        FROM avd_connections WHERE {where} AND client_version <> ''
        GROUP BY 1, 2
        """,
        params,
    )
    latest: dict[str, str] = {}
    for row in versions:
        if row[1] and version_key(row[1]) > version_key(latest.get(row[0], "")):
            latest[row[0]] = row[1]
    version_rows = [
        {
            "clientType": row[0],
            "label": client_label(row[0]),
            "version": row[1],
            "connections": int(row[2] or 0),
            "users": int(row[3] or 0),
            "successRate": _rate(row[4], int(row[4] or 0) + int(row[5] or 0)),
            "lastSeen": avd.iso(row[6]),
            "latestSeenForClient": row[1] == latest.get(row[0]),
        }
        for row in versions
    ]
    version_rows.sort(key=lambda item: (item["label"], tuple(-part for part in version_key(item["version"]))))
    latest_by_user = _query(
        database,
        f"""
        SELECT user_name, client_type, arg_max(client_version, started_at)
        FROM avd_connections WHERE {where} AND user_name <> '' AND client_version <> ''
        GROUP BY 1, 2
        """,
        params,
    )
    users_with_version = {row[0] for row in latest_by_user}
    stale = {row[0] for row in latest_by_user if row[2] != latest.get(row[1])}
    os_rows = _grouped(database, filters, pools, "regexp_extract(client_os, '^[A-Za-z]+[ A-Za-z]*')", limit=15)
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": {
            "clientTypes": len(by_type),
            "usersWithClientVersion": len(users_with_version),
            "usersNotOnLatestSeen": len(stale),
        },
        "byClient": by_type,
        "versions": version_rows,
        "byOs": os_rows,
    }


def build_coverage(database: Any, filters: AvdFilters) -> dict[str, Any]:
    inventory = store.load_inventory(database)
    if not inventory.get(avd.KIND_HOST_POOL):
        return _not_collected(filters, _NO_DATA)
    pools = inventory[avd.KIND_HOST_POOL]
    diagnostics = {item["resourceId"]: item for item in inventory.get(avd.KIND_DIAGNOSTICS, [])}
    workspaces = {item["resourceId"]: item for item in inventory.get(avd.KIND_LOG_WORKSPACE, [])}
    plans = inventory.get(avd.KIND_SCALING_PLAN, [])
    hosts = inventory.get(avd.KIND_SESSION_HOST, [])
    plan_by_pool: dict[str, dict[str, Any]] = {}
    for plan in plans:
        for reference in plan.get("hostPools", []):
            plan_by_pool[reference.get("hostPoolId", "")] = {"name": plan.get("name", ""), "enabled": reference.get("enabled", False), "id": plan["resourceId"]}
    perf_vms: set[str] = set()
    try:
        perf_vms = {row[0] for row in _query(database, "SELECT DISTINCT vm_resource_id FROM avd_host_perf_hourly WHERE hour >= ?", [filters.end - timedelta(days=7)])}
    except duckdb.CatalogException:
        perf_vms = set()
    hosts_by_pool: dict[str, list[dict[str, Any]]] = {}
    for host in hosts:
        hosts_by_pool.setdefault(host.get("hostPoolId", ""), []).append(host)

    def workspace_name(workspace_id: str) -> str:
        item = workspaces.get(workspace_id)
        return (item or {}).get("name") or avd.resource_name(workspace_id)

    pool_rows = []
    for pool in sorted(pools, key=lambda item: (item.get("name") or "").lower()):
        diag = diagnostics.get(pool["resourceId"], {})
        pool_hosts = hosts_by_pool.get(pool["resourceId"], [])
        pooled = (pool.get("hostPoolType") or "").lower() == "pooled"
        plan = plan_by_pool.get(pool["resourceId"])
        pool_rows.append(
            {
                "id": pool["resourceId"],
                "name": pool.get("name", ""),
                "hostPoolType": pool.get("hostPoolType", ""),
                "sessionHosts": len(pool_hosts),
                "hasDiagnostics": bool(diag.get("hasDiagnostics")),
                "diagnosticsRead": bool(diag),
                "missingCategories": diag.get("missingCategories", []),
                "workspaces": [workspace_name(item) for item in diag.get("workspaceIds", [])],
                "scalingPlan": plan,
                "needsScalingPlan": pooled and not (plan and plan.get("enabled")),
                "hostsWithPerfCounters": sum(1 for host in pool_hosts if host.get("vmResourceId") in perf_vms),
            }
        )
    plan_rows = []
    for plan in sorted(plans, key=lambda item: (item.get("name") or "").lower()):
        diag = diagnostics.get(plan["resourceId"], {})
        plan_rows.append(
            {
                "id": plan["resourceId"],
                "name": plan.get("name", ""),
                "hostPools": [avd.resource_name(item.get("hostPoolId")) for item in plan.get("hostPools", [])],
                "hasDiagnostics": bool(diag.get("hasDiagnostics")),
                "missingCategories": diag.get("missingCategories", []),
                "timeZone": plan.get("timeZone", ""),
            }
        )
    streams = store.stream_status(database)
    workspace_rows = []
    for workspace_id in sorted(set(workspaces) | {item["workspaceId"] for item in streams}, key=workspace_name):
        workspace_streams = [item for item in streams if item["workspaceId"] == workspace_id]
        statuses = {item.get("lastStatus") for item in workspace_streams}
        info = workspaces.get(workspace_id, {})
        workspace_rows.append(
            {
                "id": workspace_id,
                "name": workspace_name(workspace_id),
                "subscriptionId": info.get("subscriptionId", ""),
                "resourceGroup": info.get("resourceGroup", ""),
                "retentionInDays": info.get("retentionInDays"),
                "perfOnly": bool(info.get("perfOnly")),
                "access": "forbidden" if "forbidden" in statuses else ("unresolved" if info.get("unresolved") else ("ok" if workspace_streams else "pending")),
                "streams": [
                    {
                        "stream": item["stream"],
                        "status": item.get("lastStatus") or "",
                        "collectedThrough": item.get("collectedThrough"),
                        "message": item.get("lastMessage") or "",
                    }
                    for item in workspace_streams
                ],
            }
        )
    versions: dict[str, int] = {}
    os_versions: dict[str, int] = {}
    unhealthy = []
    for host in hosts:
        if host.get("agentVersion"):
            versions[host["agentVersion"]] = versions.get(host["agentVersion"], 0) + 1
        if host.get("osVersion"):
            os_versions[host["osVersion"]] = os_versions.get(host["osVersion"], 0) + 1
        if host.get("failedHealthChecks") or (host.get("status") or "").lower() == "unavailable" or (host.get("updateState") or "").lower() == "failed":
            unhealthy.append(
                {
                    "name": host.get("shortName") or host.get("name"),
                    "hostPool": avd.resource_name(host.get("hostPoolId")),
                    "status": host.get("status", ""),
                    "failedHealthChecks": host.get("failedHealthChecks", []),
                    "updateState": host.get("updateState", ""),
                    "updateErrorMessage": host.get("updateErrorMessage", ""),
                    "lastHeartBeat": host.get("lastHeartBeat"),
                }
            )
    latest_agent = max(versions, key=version_key) if versions else ""
    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "summary": {
            "hostPools": len(pools),
            "hostPoolsWithoutDiagnostics": sum(1 for row in pool_rows if row["diagnosticsRead"] and not row["hasDiagnostics"]),
            "hostPoolsMissingCategories": sum(1 for row in pool_rows if row["hasDiagnostics"] and row["missingCategories"]),
            "pooledWithoutScalingPlan": sum(1 for row in pool_rows if row["needsScalingPlan"]),
            "scaledPoolsWithoutAutoscaleLogs": sum(
                1 for row in pool_rows if row["hasDiagnostics"] and avd.AUTOSCALE_CATEGORY in row["missingCategories"]
            ),
            "workspacesForbidden": sum(1 for row in workspace_rows if row["access"] == "forbidden"),
            "sessionHosts": len(hosts),
            "hostsWithPerfCounters": sum(row["hostsWithPerfCounters"] for row in pool_rows),
            "unhealthyHosts": len(unhealthy),
            "latestAgentVersion": latest_agent,
            "hostsBehindLatestAgent": sum(count for version, count in versions.items() if version != latest_agent),
        },
        "hostPools": pool_rows,
        "scalingPlans": plan_rows,
        "workspaces": workspace_rows,
        "agentVersions": sorted(
            ({"version": key, "hosts": value, "latest": key == latest_agent} for key, value in versions.items()),
            key=lambda item: version_key(item["version"]), reverse=True,
        ),
        "osVersions": sorted(
            ({"version": key, "hosts": value} for key, value in os_versions.items()),
            key=lambda item: version_key(item["version"]), reverse=True,
        ),
        "unhealthyHosts": unhealthy,
    }
