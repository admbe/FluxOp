"""VM Watchlist: semi-live charts without breaking the snapshot invariant.

Flux serves reads from immutable analytical snapshots; nothing here touches
the mutable DuckDB file or PostgreSQL data tables. The watch endpoint reads
Azure Monitor platform metrics on demand (PT5M grain, ≤24 h window, ≤MAX_VMS
VMs per call) through the same batch client the telemetry sync uses, plus the
newest stored memory summary per VM (guest memory has no platform metric,
so it always carries its own age chip).

Two ways to choose what to watch:

* **Pins** -- VM ids the browser keeps (Inventory, a rightsizing plan, a cost
  anomaly).
* **A tag** -- every VM whose effective tag ``key`` equals ``value``, resolved
  here from the inventory (virtual tags included where the operational store
  answers, Azure tags otherwise), so a team watches "app=erp" rather than
  hunting for servers one by one. Capped at ``MAX_VMS``, and the payload
  says when the cap cut the list.

Guards, all fail-closed:

* VM ids must exist in current inventory as
  ``microsoft.compute/virtualmachines`` -- arbitrary resource ids never
  reach the metrics API.
* Server-side cache (5 min TTL): one viewer tab fleet-wide cannot turn
  into a self-inflicted metrics throttle. Per process; multi-worker hosts
  may fetch up to once per worker per window.
* The route adds its own slowapi limit on top (see ``api/main.py``).
* A token the identity cannot get is a ``WatchUnavailable``, which the route
  turns into a 503 that names the cause, never a 500.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import quote, urlencode
from urllib.request import Request

from .telemetry import _request_json

SOURCE = "vm_watch"
METHOD_VERSION = "vm-watch-v2"

API_VERSION = "2023-10-01"
# The full scope: ``.default`` is part of it. Appending another ``/.default``
# produced ``…/.default/.default``, which Entra refuses, and every watch call
# was a 500 (2026-09-20).
METRICS_SCOPE = "https://metrics.monitor.azure.com/.default"
MAX_BATCH_SIZE = 50

MAX_VMS = 25
CACHE_TTL_SECONDS = 300
MAX_WINDOW_HOURS = 24
ALLOWED_WINDOWS = (6, 24)
VM_TYPE = "microsoft.compute/virtualmachines"

# Platform metrics only: guest memory has no platform series (that is why
# Flux reads it from Log Analytics) and arrives via memory_context instead.
WATCH_METRICS = (
    "Percentage CPU",
    "Disk Read Operations/Sec",
    "Disk Write Operations/sec",
    "Network In Total",
    "Network Out Total",
)

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_cache_lock = threading.Lock()


_REGION = re.compile(r"[a-z0-9]{2,40}")
_SUBSCRIPTION = re.compile(r"[0-9A-Za-z-]{1,64}")


class WatchUnavailable(RuntimeError):
    """Azure Monitor cannot be reached for a reason the caller should see."""


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def normalize_vm_ids(raw: Any) -> list[str]:
    """Lowercased ARM ids from a comma string or list, de-duplicated."""
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        return []
    seen: list[str] = []
    for part in parts:
        key = str(part or "").strip().lower()
        if key and key not in seen:
            seen.append(key)
    return seen


def validate_request(vm_ids: list[str], window_hours: int) -> str | None:
    """Reason the request is refused, or None when it may proceed."""
    if not vm_ids:
        return "Select at least one virtual machine to watch."
    if len(vm_ids) > MAX_VMS:
        return f"At most {MAX_VMS} virtual machines per watch call."
    if window_hours not in ALLOWED_WINDOWS:
        return f"Window must be one of {', '.join(str(w) for w in ALLOWED_WINDOWS)} hours."
    if any(not item.startswith("/subscriptions/") for item in vm_ids):
        return "Watch ids must be Azure resource ids."
    return None


def known_vms(database: Any, vm_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Inventory VMs among the ids (name, subscription, region for batching)."""
    if not vm_ids:
        return {}
    placeholders = ", ".join("?" for _ in vm_ids)
    with database.connect(read_only=True) as db:
        rows = db.execute(
            f"""
            SELECT lower(resource_id), name, subscription_id, region
            FROM resources_current
            WHERE lower(resource_id) IN ({placeholders})
              AND lower(resource_type) = '{VM_TYPE}'
            """,
            vm_ids,
        ).fetchall()
    return {
        str(row[0]): {
            "resourceId": str(row[0]),
            "name": row[1] or str(row[0]).rsplit("/", 1)[-1],
            "subscriptionId": row[2] or "",
            "region": row[3] or "",
        }
        for row in rows
    }


# ---------------------------------------------------------------- tags


def _tag_value(entry: Any) -> str:
    """A virtual-tag entry is ``{"value": …, "source": …}``; an Azure tag is a string."""
    if isinstance(entry, Mapping):
        return str(entry.get("value") or "")
    return str(entry or "")


def vm_tag_index(database: Any) -> dict[str, dict[str, Any]]:
    """Every inventory VM with its effective tags: ``{id: {name, subscriptionId,
    region, tags: {key: value}}}``. Virtual tags come from the operational
    store when it answers; otherwise the resource's own Azure tags."""
    with _cache_lock:
        hit = _cache.get("tags")
        if hit and time.time() - hit[0] < CACHE_TTL_SECONDS:
            return dict(hit[1])
    with database.connect(read_only=True) as db:
        rows = db.execute(
            f"""
            SELECT lower(resource_id), name, subscription_id, region, tags_json
            FROM resources_current
            WHERE lower(resource_type) = '{VM_TYPE}'
            """
        ).fetchall()
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            tags = json.loads(row[4] or "{}") if isinstance(row[4], str) else dict(row[4] or {})
        except (TypeError, ValueError):
            tags = {}
        index[str(row[0])] = {
            "resourceId": str(row[0]),
            "name": row[1] or str(row[0]).rsplit("/", 1)[-1],
            "subscriptionId": row[2] or "",
            "region": row[3] or "",
            "tags": {str(key): str(value) for key, value in (tags or {}).items() if value not in (None, "")},
            "virtual": False,
        }
    lookup = getattr(database, "effective_virtual_tags_for", None)
    if lookup is not None and index:
        try:
            effective = lookup(list(index))
        except Exception:  # noqa: BLE001 - virtual tags are an enrichment, never a dependency
            effective = {}
        for resource_id, tags in (effective or {}).items():
            entry = index.get(str(resource_id).lower())
            if entry is None or not isinstance(tags, Mapping):
                continue
            merged = dict(entry["tags"])
            for key, value in tags.items():
                text = _tag_value(value)
                if text:
                    merged[str(key)] = text
            entry["tags"] = merged
            entry["virtual"] = True
    with _cache_lock:
        _cache["tags"] = (time.time(), index)
    return dict(index)


def tag_catalogue(database: Any) -> dict[str, Any]:
    """Tag keys and values across inventory VMs, with how many VMs carry each."""
    index = vm_tag_index(database)
    counts: dict[str, dict[str, int]] = {}
    for entry in index.values():
        for key, value in entry["tags"].items():
            counts.setdefault(key, {})
            counts[key][value] = counts[key].get(value, 0) + 1
    keys = [
        {
            "key": key,
            "vms": sum(values.values()),
            "values": [{"value": value, "vms": count} for value, count in sorted(values.items(), key=lambda item: (-item[1], item[0].lower()))],
        }
        for key, values in counts.items()
    ]
    keys.sort(key=lambda item: (-item["vms"], item["key"].lower()))
    return {
        "keys": keys,
        "vms": len(index),
        "virtualTags": any(entry["virtual"] for entry in index.values()),
        "maxVms": MAX_VMS,
    }


def vms_by_tag(database: Any, key: str, value: str) -> tuple[list[str], int]:
    """VM ids whose effective tag ``key`` equals ``value`` (case-insensitive on
    both), name order, capped at MAX_VMS; and how many matched before the cap."""
    wanted_key = str(key or "").strip().lower()
    wanted_value = str(value or "").strip().lower()
    if not wanted_key or not wanted_value:
        return [], 0
    matches = [
        entry
        for entry in vm_tag_index(database).values()
        if any(k.lower() == wanted_key and v.lower() == wanted_value for k, v in entry["tags"].items())
    ]
    matches.sort(key=lambda entry: entry["name"].lower())
    return [entry["resourceId"] for entry in matches[:MAX_VMS]], len(matches)


# ---------------------------------------------------------------- series


def memory_context(database: Any, vm_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Newest memory summary per VM from any collected source.

    Guest memory percent only exists in Log Analytics / LogicMonitor
    summaries, hours old by construction — the caller renders its age,
    never a fresh timestamp.
    """
    if not vm_ids:
        return {}
    placeholders = ", ".join("?" for _ in vm_ids)
    with database.connect(read_only=True) as db:
        try:
            rows = db.execute(
                f"""
                SELECT resource_id, metric, source, average, p95, maximum,
                       last_value, last_observed_at, window_end, unit
                FROM telemetry_metric_summaries
                WHERE lower(resource_id) IN ({placeholders})
                  AND lower(metric) LIKE '%memory%'
                QUALIFY row_number() OVER (
                    PARTITION BY resource_id ORDER BY window_end DESC
                ) = 1
                """,
                vm_ids,
            ).fetchall()
        except Exception:
            return {}
    return {
        str(row[0]): {
            "metric": row[1],
            "source": row[2],
            "average": row[3],
            "p95": row[4],
            "maximum": row[5],
            "lastValue": row[6],
            "lastObservedAt": str(row[7] or ""),
            "windowEnd": str(row[8] or ""),
            "unit": row[9] or "",
        }
        for row in rows
    }


def fetch_series(
    credential: Any,
    endpoint: str,
    targets: list[dict[str, Any]],
    window_hours: int,
    *,
    now: datetime | None = None,
    errors: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """PT5M platform series per VM id: {metric, unit, points [[iso, v]]}.

    Uses the regional Azure Monitor metrics data plane
    (``{region}.metrics.monitor.azure.com/.../metrics:getBatch``) with the
    resource ids in the body, the same call ``telemetry.AzureMonitorProvider``
    makes. The first version posted an empty body to an ARM path, so every
    batch failed and was swallowed: the page showed "CPU <1 min old" over an
    empty chart (2026-09-22). Batch failures now land in ``errors``.

    ``endpoint`` is kept for the signature; the data plane is regional."""
    del endpoint
    moment = _utc(now or datetime.now(timezone.utc))
    start = moment - timedelta(hours=window_hours)
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for target in targets:
        key = (str(target.get("subscriptionId") or ""), str(target.get("region") or "").replace(" ", "").lower())
        grouped.setdefault(key, []).append(target)
    result: dict[str, list[dict[str, Any]]] = {}
    if not grouped:
        return result
    try:
        token = credential.get_token(METRICS_SCOPE).token
    except Exception as error:  # noqa: BLE001 - surfaced to the caller with its cause
        raise WatchUnavailable(
            f"Azure Monitor refused a token for the Flux identity ({type(error).__name__}: {str(error)[:200]})."
        ) from error
    for (subscription_id, region), batch in grouped.items():
        if not subscription_id or not region:
            if errors is not None:
                errors.append(f"{len(batch)} VM(s) have no subscription or region in inventory; no series requested.")
            continue
        # The region becomes the host name the bearer token is sent to; an
        # inventory value that is not a plain Azure location is refused.
        if not _REGION.fullmatch(region) or not _SUBSCRIPTION.fullmatch(subscription_id):
            if errors is not None:
                errors.append(f"{len(batch)} VM(s) have an unexpected region or subscription in inventory; no series requested.")
            continue
        for offset in range(0, len(batch), MAX_BATCH_SIZE):
            chunk = batch[offset : offset + MAX_BATCH_SIZE]
            query = urlencode(
                {
                    "api-version": API_VERSION,
                    "metricnames": ",".join(WATCH_METRICS),
                    "metricnamespace": "microsoft.compute/virtualMachines",
                    "starttime": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "endtime": moment.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "interval": "PT5M",
                    "aggregation": "average",
                }
            )
            url = (
                f"https://{region}.metrics.monitor.azure.com/subscriptions/"
                f"{quote(subscription_id, safe='')}/metrics:getBatch?{query}"
            )
            try:
                payload = _request_json(
                    Request(
                        url,
                        data=json.dumps({"resourceids": [target["resourceId"] for target in chunk]}).encode("utf-8"),
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        method="POST",
                    ),
                    timeout=60,
                )
            except Exception as error:  # noqa: BLE001 - reported per batch, other regions still load
                if errors is not None:
                    errors.append(f"Azure Monitor {region}: {str(error)[:300]}")
                for target in chunk:
                    result[str(target["resourceId"]).lower()] = []
                continue
            blocks = payload.get("values") or payload.get("responses") or []
            by_id = {
                str(item.get("resourceid") or item.get("resourceId") or "").lower(): item
                for item in blocks
                if isinstance(item, dict)
            }
            for target in chunk:
                key = str(target["resourceId"]).lower()
                block = by_id.get(key, {})
                metrics = block.get("value", []) if isinstance(block, dict) else []
                series = []
                for metric in metrics or []:
                    points: list[list[Any]] = []
                    for stream in metric.get("timeseries", []):
                        for point in stream.get("data", []):
                            value = next(
                                (
                                    point.get(field)
                                    for field in ("average", "maximum", "total")
                                    if point.get(field) is not None
                                ),
                                None,
                            )
                            if value is None:
                                continue
                            points.append([str(point.get("timeStamp") or ""), float(value)])
                    if points:
                        points.sort(key=lambda item: item[0])
                        series.append(
                            {
                                "metric": metric.get("name", {}).get("value", ""),
                                "unit": metric.get("unit", ""),
                                "points": points,
                            }
                        )
                result[key] = series
    return result


def build_payload(
    database: Any,
    credential: Any,
    endpoint: str,
    vm_ids: list[str],
    window_hours: int,
    *,
    now: datetime | None = None,
    tag: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Validated watch payload; unknown ids are reported, never fetched.

    With ``tag`` the ids come from the inventory instead of the caller."""
    moment = _utc(now or datetime.now(timezone.utc))
    matched = 0
    if tag is not None:
        vm_ids, matched = vms_by_tag(database, tag[0], tag[1])
    known = known_vms(database, vm_ids)
    unknown = [item for item in vm_ids if item not in known]
    cache_key = "|".join(sorted(known)) + f"@{window_hours}"
    tag_info = (
        {"key": tag[0], "value": tag[1], "matched": matched, "truncated": matched > len(vm_ids)}
        if tag is not None
        else None
    )
    with _cache_lock:
        hit = _cache.get(cache_key)
        if hit and moment.timestamp() - hit[0] < CACHE_TTL_SECONDS:
            payload = dict(hit[1])
            payload["cacheHit"] = True
            payload["unknownIds"] = unknown
            payload["tag"] = tag_info
            return payload
    errors: list[str] = []
    series = fetch_series(
        credential, endpoint, list(known.values()), window_hours, now=moment, errors=errors
    )
    memory = memory_context(database, list(known))
    vms = []
    for key in sorted(known, key=lambda item: known[item]["name"].lower()):
        item = known[key]
        vms.append(
            {
                "resourceId": key,
                "name": item["name"],
                "series": series.get(key, []),
                "seriesCount": len(series.get(key, [])),
                "memory": memory.get(key),
            }
        )
    payload = {
        "vms": vms,
        "unknownIds": unknown,
        "tag": tag_info,
        "windowHours": window_hours,
        "fetchedAt": moment.isoformat(timespec="seconds"),
        "errors": errors,
        "cacheHit": False,
        "cacheTtlSeconds": CACHE_TTL_SECONDS,
        "maxVms": MAX_VMS,
        "methodVersion": METHOD_VERSION,
    }
    # A payload with a failed batch is not cached: one 429 or timeout would
    # otherwise pin empty charts for every viewer of these VMs for 5 minutes.
    if not errors:
        with _cache_lock:
            _cache[cache_key] = (moment.timestamp(), payload)
    return payload


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
