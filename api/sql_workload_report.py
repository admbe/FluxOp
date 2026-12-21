"""Reports > SQL: every SQL workload in the estate with Flux's data joined on.

``build_report`` classifies current inventory with ``api.sql_workloads`` (so
the page works before the ``workload = SQL`` virtual tag exists) and joins:

- month-to-date actual cost (``costs_current``), last complete month
  (``cost_fields.LastMonthCosts``) and the run-rate projection
  (``valuation.monthly_run_rate``);
- right-sizing status and target (``rightsizing_recommendations``);
- disk-tiering savings of the disks attached to each SQL VM;
- powered-on hours over the last seven days (``vm_power_on_hours_daily``)
  and the ``AutoSchedule`` tag;
- SQL licence charges on the bill (FOCUS ``Virtual Machines Licenses``
  meters naming SQL Server: PAYG VMs carry them, AHUB VMs do not);
- open and acknowledged opportunities whose resource is a SQL resource;
- whether the virtual tag is configured and applied;
- the Posture section (``api.sql_posture``): Azure SQL server exposure and
  identity from the last good ``flux-daily`` collection, Advisor
  recommendations of every category on SQL resources, and the activity log
  over the last 30 days.

Every join is optional: a missing table or an empty store adds a limitation
line instead of failing the report. Docs: docs/SQL-WORKLOADS.md.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
import json
import logging
from typing import Any, Iterable, Mapping

import duckdb

from . import sql_posture as posture
from . import sql_posture_store as posture_store
from . import sql_workloads as sqlw
from . import sql_paas_metrics as paas
from .cost_fields import LastMonthCosts, last_month_window
from .power_state import normalize_power_state
from .valuation import monthly_run_rate

_logger = logging.getLogger(__name__)

REPORT_ID = "sql-workloads"
METHOD_VERSION = "sql-workloads.2026-09.2"
ON_HOURS_DAYS = 7
AUTO_SCHEDULE_TAG = "autoschedule"
OPPORTUNITY_FETCH_LIMIT = 2000

ARC_MACHINE_TYPE = "microsoft.hybridcompute/machines"

# Types the report loads: SQL types by prefix, plus VMs (name/image/registration
# link), their disks and NICs (dependencies) and Arc machines (Arc SQL hosts).
_EXACT_TYPES = (sqlw.VIRTUAL_MACHINE_TYPE, sqlw.DISK_TYPE, sqlw.NIC_TYPE, ARC_MACHINE_TYPE)

_INVENTORY_SQL = """
    SELECT resource.resource_id, resource.name, resource.resource_type,
           resource.subscription_id, resource.subscription_name,
           resource.resource_group, resource.region, resource.sku,
           resource.managed_by, resource.tags_json, resource.raw_json,
           cost.mtd, cost.period_start, cost.period_end, cost.currency
    FROM resources_current AS resource
    LEFT JOIN (
        SELECT lower(resource_id) AS resource_id, sum(amount) AS mtd,
               min(period_start) AS period_start, max(period_end) AS period_end,
               max(currency) AS currency
        FROM costs_current
        WHERE cost_type = 'ActualCost'
        GROUP BY lower(resource_id)
    ) AS cost ON cost.resource_id = lower(resource.resource_id)
    WHERE lower(resource.resource_type) IN (?, ?, ?, ?)
       OR lower(resource.resource_type) LIKE 'microsoft.sql/%'
       OR lower(resource.resource_type) LIKE 'microsoft.sqlvirtualmachine/%'
       OR lower(resource.resource_type) LIKE 'microsoft.azurearcdata/sqlserverinstances%'
"""

_LICENCE_SQL = """
    SELECT lower(resource_id), sum(billed_cost), max(billing_currency)
    FROM focus_cost_current
    WHERE lower(meter_category) = ?
      AND (lower(meter_subcategory) LIKE ? OR lower(meter_name) LIKE ?)
      AND charge_period_start >= ? AND charge_period_start < ?
    GROUP BY lower(resource_id)
"""


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None
    return None


def _round(value: Any) -> float | None:
    return None if value is None else round(float(value), 2)


def load_inventory_rows(database: Any) -> list[dict[str, Any]]:
    """Current inventory rows the classifier and the report need, with MTD cost."""
    with database.connect(read_only=True) as db:
        rows = db.execute(_INVENTORY_SQL, list(_EXACT_TYPES)).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            tags = json.loads(row[9] or "{}")
        except (TypeError, ValueError):
            tags = {}
        items.append(
            {
                "resourceId": row[0],
                "name": row[1] or "",
                "resourceType": str(row[2] or "").lower(),
                "subscriptionId": row[3] or "",
                "subscriptionName": row[4] or row[3] or "",
                "resourceGroup": row[5] or "",
                "region": row[6] or "",
                "sku": row[7] or "",
                "managedBy": row[8] or "",
                "tags": tags if isinstance(tags, dict) else {},
                "raw_json": row[10],
                "mtdCost": _round(row[11]),
                "mtdPeriodStart": _as_date(row[12]),
                "mtdPeriodEnd": _as_date(row[13]),
                "currency": row[14] or "",
            }
        )
    return items


# --- optional joins -----------------------------------------------------------


def _rightsizing_by_vm(database: Any, limitations: list[str]) -> dict[str, dict[str, Any]]:
    try:
        payload = database.rightsizing_recommendations(limit=OPPORTUNITY_FETCH_LIMIT)
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: right-sizing unavailable: %s", error)
        limitations.append("Right-sizing status is unavailable (no proposal run or store).")
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in payload.get("items") or []:
        key = str(item.get("resourceId") or "").lower()
        if key and key not in result:
            result[key] = {
                "status": item.get("status") or "",
                "currentSku": item.get("currentSku") or "",
                "targetSku": item.get("targetSku") or "",
                "estimatedMonthlySaving": _round(item.get("estimatedMonthlySaving")),
                "currency": item.get("currency") or "",
            }
    return result


def _disk_tiering_by_vm(database: Any, limitations: list[str]) -> dict[str, dict[str, Any]]:
    try:
        from .disk_tiering_store import build_report as disk_report

        payload = disk_report(database)
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: disk tiering unavailable: %s", error)
        limitations.append("Disk-tiering savings are unavailable (no assessment run).")
        return {}
    if payload.get("status") != "ok":
        limitations.append("Disk-tiering savings are unavailable (no assessment run).")
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in payload.get("items") or []:
        vm_id = str(item.get("vmId") or "").lower()
        saving = float(item.get("monthlySavings") or 0.0)
        if not vm_id:
            continue
        entry = result.setdefault(vm_id, {"disks": 0, "candidates": 0, "monthlySavings": 0.0})
        entry["disks"] += 1
        if saving > 0:
            entry["candidates"] += 1
            entry["monthlySavings"] = round(entry["monthlySavings"] + saving, 2)
    return result


def _on_hours_by_vm(database: Any, today: date, limitations: list[str]) -> dict[str, dict[str, Any]]:
    start = today - timedelta(days=ON_HOURS_DAYS)
    try:
        rows = database.vm_power_day_rows(start, today - timedelta(days=1))
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: on-hours unavailable: %s", error)
        limitations.append("Powered-on hours are unavailable (VM power sampling not running).")
        return {}
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row.get("resourceId") or "").lower()
        entry = result.setdefault(
            key, {"days": 0, "onHours": 0.0, "coverageHours": 0.0, "autoSchedule": ""}
        )
        entry["days"] += 1
        entry["onHours"] = round(entry["onHours"] + float(row.get("onHours") or 0.0), 2)
        entry["coverageHours"] = round(entry["coverageHours"] + float(row.get("coverageHours") or 0.0), 2)
        if row.get("autoSchedule"):
            entry["autoSchedule"] = str(row["autoSchedule"])
    return result


def _licence_charges(
    database: Any, start: date, end: date, limitations: list[str], label: str
) -> dict[str, tuple[float, str]] | None:
    try:
        with database.connect(read_only=True) as db:
            rows = db.execute(
                _LICENCE_SQL,
                [
                    sqlw.SQL_LICENCE_METER_CATEGORY,
                    sqlw.SQL_LICENCE_METER_PATTERN,
                    sqlw.SQL_LICENCE_METER_PATTERN,
                    datetime(start.year, start.month, start.day, tzinfo=timezone.utc),
                    datetime(end.year, end.month, end.day, tzinfo=timezone.utc),
                ],
            ).fetchall()
    except duckdb.Error as error:
        _logger.warning("sql report: FOCUS licence charges unavailable: %s", error)
        limitations.append(f"SQL licence charges ({label}) are unavailable: no FOCUS cost data.")
        return None
    return {str(row[0]): (float(row[1] or 0.0), str(row[2] or "")) for row in rows}


def _opportunities(database: Any, sql_ids: set[str], limitations: list[str]) -> list[dict[str, Any]]:
    try:
        payload = database.opportunities(
            limit=OPPORTUNITY_FETCH_LIMIT, acknowledgement="all", include_governance=True
        )
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: opportunities unavailable: %s", error)
        limitations.append("Opportunities could not be read.")
        return []
    items: list[dict[str, Any]] = []
    for item in payload.get("items") or []:
        resource_id = str(item.get("resourceId") or "").lower()
        related = str(item.get("relatedResourceId") or "").lower()
        if resource_id not in sql_ids and related not in sql_ids:
            continue
        acknowledgement = item.get("acknowledgement")
        items.append(
            {
                "id": item.get("id"),
                "kind": item.get("kind") or "",
                "title": item.get("title") or "",
                "source": item.get("source") or "",
                "category": item.get("category") or "",
                "impact": item.get("impact") or "",
                "confidence": item.get("confidence") or "",
                "resourceId": item.get("resourceId") or "",
                "resourceName": item.get("resourceName") or "",
                "resourceType": item.get("resourceType") or "",
                "estimatedMonthlySavings": _round(item.get("estimatedMonthlySavings")),
                "savingsCurrency": item.get("savingsCurrency") or "",
                "lifecycleStatus": item.get("lifecycleStatus") or "open",
                "acknowledgementStatus": (
                    str(acknowledgement.get("status") or "")
                    if isinstance(acknowledgement, dict)
                    else ""
                ),
                "acknowledgedBy": (
                    str(acknowledgement.get("actor") or acknowledgement.get("acknowledgedBy") or "")
                    if isinstance(acknowledgement, dict)
                    else ""
                ),
            }
        )
    if int(payload.get("total") or 0) > OPPORTUNITY_FETCH_LIMIT:
        limitations.append(
            f"Only the first {OPPORTUNITY_FETCH_LIMIT:,} opportunities were scanned for SQL resources."
        )
    return items


def _virtual_tag_status(
    database: Any, sql_ids: Iterable[str], limitations: list[str]
) -> dict[str, Any]:
    ids = sorted(sql_ids)
    status = {
        "dimension": "workload",
        "value": "SQL",
        "configured": False,
        "activeRules": 0,
        "taggedCount": 0,
        "untaggedCount": len(ids),
        "bySource": {},
    }
    try:
        rules = database.virtual_tag_rules(include_inactive=False)
        status["activeRules"] = sum(
            1
            for rule in rules
            if str(rule.get("tagKey") or "").lower() == "workload"
            and str(rule.get("tagValue") or "").upper() == "SQL"
            and rule.get("effect", "include") == "include"
        )
        status["configured"] = status["activeRules"] > 0
        effective = database.effective_virtual_tags_for(ids) if ids else {}
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: virtual tag state unavailable: %s", error)
        limitations.append("Virtual-tag state could not be read.")
        return status
    sources: Counter[str] = Counter()
    tagged = 0
    for key in ids:
        resolved = (effective.get(key) or {}).get("workload") or {}
        if str(resolved.get("value") or "").upper() == "SQL":
            tagged += 1
            sources[str(resolved.get("source") or "")] += 1
    status["taggedCount"] = tagged
    status["untaggedCount"] = len(ids) - tagged
    status["bySource"] = dict(sources)
    return status


def _posture(
    database: Any,
    sql_ids: Iterable[str],
    inventory_server_ids: Iterable[str],
    now: datetime,
    limitations: list[str],
) -> dict[str, Any]:
    """The Posture section from the stored collections; never raises."""
    window_start = now - timedelta(days=posture.ACTIVITY_DAYS)
    try:
        good_servers, servers = posture_store.load_current_servers(database)
        server_source = posture_store.latest_source(database, posture_store.SOURCE_SERVERS, good_only=False)
        good_activity, events = posture_store.load_activity_events(database, start=window_start, end=now)
        activity_source = posture_store.latest_source(database, posture_store.SOURCE_ACTIVITY, good_only=False)
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: posture store unavailable: %s", error)
        limitations.append("SQL posture could not be read.")
        good_servers, servers, server_source, good_activity, events, activity_source = None, [], None, None, [], None
    try:
        advisor_rows = posture_store.load_advisor_rows(database)
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: advisor rows unavailable: %s", error)
        limitations.append("Advisor recommendations could not be read for the Posture section.")
        advisor_rows = []
    return posture.build_posture_section(
        servers=servers,
        servers_collected_at=(good_servers or {}).get("collectedAt"),
        server_source=server_source,
        advisor_rows=advisor_rows,
        events=events,
        activity_collected_at=(good_activity or {}).get("collectedAt"),
        activity_source=activity_source,
        sql_ids=sql_ids,
        inventory_server_ids=inventory_server_ids,
        window_start=window_start,
        window_end=now,
        limitations=limitations,
    )


def _azure_sql_summaries(database: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """Latest ``azure_sql`` telemetry summaries per resource per metric."""
    with database.connect(read_only=True) as db:
        try:
            rows = db.execute(
                """
                SELECT resource_id, metric, average, p95, maximum, last_value,
                       sample_count, coverage_percent, window_start, window_end,
                       unit, aggregation_method, lineage_json
                FROM telemetry_metric_summaries
                WHERE source = 'azure_sql'
                QUALIFY row_number() OVER (
                    PARTITION BY resource_id, metric ORDER BY window_end DESC
                ) = 1
                """
            ).fetchall()
        except Exception:
            return {}
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        try:
            lineage = json.loads(row[12] or "{}")
        except ValueError:
            lineage = {}
        grouped.setdefault(str(row[0]).lower(), {})[str(row[1])] = {
            "average": row[2],
            "p95": row[3],
            "maximum": row[4],
            "lastValue": row[5],
            "sampleCount": row[6],
            "coveragePercent": row[7],
            "windowStart": str(row[8]),
            "windowEnd": str(row[9]),
            "unit": row[10] or "",
            "runway": (lineage.get("runway") or None) if isinstance(lineage, dict) else None,
        }
    return grouped


def _utilization(
    database: Any,
    classifications: Mapping[str, Mapping[str, Any]],
    by_id: Mapping[str, Mapping[str, Any]],
    limitations: list[str],
) -> dict[str, Any]:
    """PaaS utilization verdicts, pool candidates and storage runway.

    Reads the shared ``azure_sql`` summaries; a missing collection reads
    empty (every database ``unknown``) instead of failing the report.
    """
    try:
        summaries = _azure_sql_summaries(database)
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: azure_sql summaries unavailable: %s", error)
        limitations.append("SQL PaaS utilization is unavailable (no azure_sql collection yet).")
        summaries = {}
    if not summaries:
        limitations.append(
            "No SQL PaaS metrics have been collected yet — run `python -m api.jobs sql-paas`."
        )
    databases: list[dict[str, Any]] = []
    runways: list[dict[str, Any]] = []
    for key, classification in classifications.items():
        if classification.get("kind") not in ("azure_sql_database", "azure_sql_managed_instance"):
            continue
        row = by_id.get(key, {})
        stats = summaries.get(key, {})
        verdict = paas.classify_database(stats)
        raw = {}
        try:
            raw = json.loads(row.get("raw_json") or "{}")
        except ValueError:
            pass
        props = raw.get("properties") if isinstance(raw.get("properties"), Mapping) else {}
        in_pool = bool(props.get("elasticPoolId"))
        edition = str(classification.get("tier") or row.get("sku") or "")
        server_id = str(classification.get("serverId") or "")
        item = {
            "resourceId": key,
            "name": row.get("name") or key.rsplit("/", 1)[-1],
            "kind": classification.get("kind"),
            "serverId": server_id,
            "serverName": server_id.rsplit("/", 1)[-1] if "/" in server_id else "",
            "edition": edition,
            "sku": str(classification.get("sku") or row.get("sku") or ""),
            "inPool": in_pool,
            "status": verdict["status"],
            "reasons": verdict["reasons"],
            "coveragePercent": verdict["coveragePercent"],
            "cpuP95": (stats.get("cpu_percent") or {}).get("p95"),
            "dtuP95": (stats.get("dtu_consumption_percent") or {}).get("p95"),
            "storagePct": (stats.get("storage_percent") or {}).get("lastValue"),
        }
        dtu = item["dtuP95"]
        databases.append({**item, "dtuP95": dtu})
        storage = stats.get("storage_percent") or {}
        runway = storage.get("runway") or {}
        if runway.get("daysToFull") is not None or (runway.get("basis") or "") in ("falling", "flat"):
            runways.append(
                {
                    "resourceId": key,
                    "name": item["name"],
                    "currentPct": runway.get("currentPct"),
                    "slopePctPerDay": runway.get("slopePctPerDay"),
                    "daysToFull": runway.get("daysToFull"),
                    "label": paas.runway_label(runway),
                }
            )
    pool_inputs = [
        {
            "serverId": item["serverId"],
            "serverName": item["serverName"],
            "databaseName": item["name"],
            "resourceId": item["resourceId"],
            "edition": item["edition"],
            "inPool": item["inPool"],
            "status": item["status"],
            "dtuP95": item["dtuP95"],
        }
        for item in databases
    ]
    runways.sort(
        key=lambda item: (item["daysToFull"] is None, item["daysToFull"] or 0)
    )
    counts: dict[str, int] = {}
    for item in databases:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "databases": sorted(databases, key=lambda item: item["name"].lower()),
        "counts": counts,
        "poolCandidates": paas.pool_candidates(pool_inputs),
        "storageRunway": runways,
        "methodVersion": paas.METHOD_VERSION,
    }


def _license(
    database: Any,
    classifications: Mapping[str, Mapping[str, Any]],
    limitations: list[str],
) -> dict[str, Any]:
    """License findings: PAYG registrations, unregistered SQL VMs, Arc rows."""
    try:
        _, rows = posture_store.load_extended_signals(
            database, [posture_store.KIND_LICENSE]
        )
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: license signals unavailable: %s", error)
        limitations.append("SQL license signals are unavailable.")
        return {"registrations": [], "unregisteredVms": [], "arc": [], "paygCount": 0}
    registrations = []
    arc = []
    registered_vm_ids: set[str] = set()
    for item in rows:
        record = {key: value for key, value in item.items() if key not in ("kind",)}
        resource_id = str(item.get("resourceId") or "")
        if "azurearcdata" in resource_id:
            arc.append(record)
            continue
        registrations.append(record)
        for key in ("sqlVmResourceId", "sqlVmResourceid", "virtualMachineResourceId"):
            vm_link = str(record.get(key) or "").lower()
            if vm_link:
                registered_vm_ids.add(vm_link)
    payg = [item for item in registrations if posture.FLAG_LICENSE_PAYG_REVIEW in (item.get("flags") or [])]
    unregistered = sorted(
        key
        for key, classification in classifications.items()
        if classification.get("kind") == "sql_vm"
        and not classification.get("registrationId")
        and key not in registered_vm_ids
    )
    return {
        "registrations": registrations,
        "paygCount": len(payg),
        "payg": [{"resourceId": item.get("resourceId"), "name": item.get("name")} for item in payg],
        "arc": arc,
        "unregisteredVms": unregistered,
        "unregisteredCount": len(unregistered),
    }


def _protection(servers: list[dict[str, Any]]) -> dict[str, Any]:
    """TDE / Defender / VA / backup / HA rollup from the server records."""
    summary = {
        "servers": len(servers),
        "tdeOff": 0,
        "defenderOff": 0,
        "vaScansOff": 0,
        "pitrShort": 0,
        "noLtr": 0,
        "noDr": 0,
        "notCollected": 0,
    }
    details: list[dict[str, Any]] = []
    for record in servers:
        sources = record.get("sources") or {}
        collected = any(
            sources.get(key) == "collected"
            for key in ("databases", "defender", "vulnerabilityAssessment", "failoverGroups")
        )
        if not collected:
            summary["notCollected"] += 1
            continue
        flags = set(record.get("flags") or [])
        item = {
            "resourceId": record.get("resourceId"),
            "name": record.get("name"),
            "databaseCount": record.get("databaseCount") or 0,
            "defenderState": record.get("defenderState"),
            "vaScansEnabled": record.get("vaScansEnabled"),
            "failoverGroups": record.get("failoverGroups") or [],
            "databases": [
                {
                    "name": db.get("name"),
                    "tdeStatus": db.get("tdeStatus"),
                    "pitrDays": db.get("pitrDays"),
                    "backupStorageRedundancy": db.get("backupStorageRedundancy"),
                    "longTermRetention": db.get("longTermRetention"),
                    "zoneRedundant": db.get("zoneRedundant"),
                }
                for db in (record.get("databases") or [])
            ],
            "flags": sorted(
                flag
                for flag in flags
                if flag
                in (
                    posture.FLAG_TDE_OFF, posture.FLAG_DEFENDER_OFF, posture.FLAG_VA_SCANS_OFF,
                    posture.FLAG_BACKUP_PITR_SHORT, posture.FLAG_BACKUP_NO_LTR, posture.FLAG_HA_NO_DR,
                )
            ),
        }
        if posture.FLAG_TDE_OFF in flags:
            summary["tdeOff"] += 1
        if posture.FLAG_DEFENDER_OFF in flags:
            summary["defenderOff"] += 1
        if posture.FLAG_VA_SCANS_OFF in flags:
            summary["vaScansOff"] += 1
        if posture.FLAG_BACKUP_PITR_SHORT in flags:
            summary["pitrShort"] += 1
        if posture.FLAG_BACKUP_NO_LTR in flags:
            summary["noLtr"] += 1
        if posture.FLAG_HA_NO_DR in flags:
            summary["noDr"] += 1
        details.append(item)
    return {"summary": summary, "servers": sorted(details, key=lambda item: str(item.get("name") or ""))}


def _vm_disks(database: Any, limitations: list[str]) -> list[dict[str, Any]]:
    """SQL VM disk-caching findings against SQL best practice."""
    try:
        _, rows = posture_store.load_extended_signals(database, [posture_store.KIND_VM_DISK])
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: vm disk findings unavailable: %s", error)
        limitations.append("SQL VM disk-caching findings are unavailable.")
        return []
    return [
        {
            "vmId": item.get("resourceId"),
            "disk": item.get("disk"),
            "lun": item.get("lun") or "",
            "setting": item.get("setting"),
            "expected": item.get("expected"),
            "flag": item.get("flag"),
            "flagLabel": posture.FLAG_LABELS.get(item.get("flag") or "", item.get("flag") or ""),
        }
        for item in rows
    ]


def _guest(database: Any, limitations: list[str]) -> dict[str, Any]:
    """LAW guest signals per SQL host: counters, heartbeat, OOM, ERRORLOG."""
    try:
        source, rows = posture_store.load_extended_signals(database, [posture_store.KIND_GUEST])
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: guest signals unavailable: %s", error)
        limitations.append("SQL guest signals are unavailable.")
        return {"hosts": [], "collectedAt": None, "vetoes": 0, "sick": 0}
    vetoes = sum(1 for item in rows if item.get("oom", {}).get("vetoDownsize"))
    sick = sum(1 for item in rows if (item.get("errorlog") or {}).get("status") == "sick")
    return {
        "hosts": sorted(rows, key=lambda item: str(item.get("resourceId") or "")),
        "collectedAt": (source or {}).get("collectedAt"),
        "vetoes": vetoes,
        "sick": sick,
        "hostCount": len(rows),
    }


# --- the report -----------------------------------------------------------------


def _cost_fields(row: Mapping[str, Any], last_month: Any) -> dict[str, Any]:
    mtd = row.get("mtdCost")
    start, end = row.get("mtdPeriodStart"), row.get("mtdPeriodEnd")
    run_rate = monthly_run_rate(mtd, start, end) if mtd is not None and start and end else None
    return {
        "actualM2DCost": mtd,
        "mtdPeriodStart": start.isoformat() if start else None,
        "mtdPeriodEnd": end.isoformat() if end else None,
        "actualLastMonthCost": (
            last_month.amount(row.get("resourceId"), row.get("subscriptionId"))
            if last_month is not None
            else None
        ),
        "actualMonthlyCostRunRate": run_rate,
        "currency": row.get("currency") or "",
    }


def _base_item(row: Mapping[str, Any], classification: Mapping[str, Any], last_month: Any) -> dict[str, Any]:
    return {
        "resourceId": row["resourceId"],
        "name": row["name"],
        "resourceType": row["resourceType"],
        "kind": classification["kind"],
        "subscriptionId": row["subscriptionId"],
        "subscriptionName": row["subscriptionName"],
        "resourceGroup": row["resourceGroup"],
        "region": row["region"],
        "edition": classification.get("edition") or "",
        "licence": classification.get("licence") or "",
        "version": classification.get("version") or "",
        "image": classification.get("image") or "",
        **_cost_fields(row, last_month),
    }


def _sum(values: Iterable[float | None]) -> float | None:
    """Sum that is None when any input is None (a partial sum would mislead)."""
    total = 0.0
    for value in values:
        if value is None:
            return None
        total += value
    return round(total, 2)


def _sum_known(values: Iterable[float | None]) -> float:
    return round(sum(value for value in values if value is not None), 2)


def build_report(database: Any, *, today: date | None = None, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    limitations: list[str] = []
    rows = load_inventory_rows(database)
    # VMs a person tagged workload = SQL by hand: SQL Server inside the guest
    # with no registration, no SQL image and no "sql" in the name is invisible
    # to Azure, so the tag is the only evidence (docs/SQL-WORKLOADS.md).
    try:
        tagged_vm_ids = database.hand_tagged_resource_ids(sqlw.WORKLOAD_TAG_KEY, sqlw.WORKLOAD_TAG_VALUE)
    except Exception as error:  # noqa: BLE001 - optional signal, classifier stands without it
        _logger.warning("sql report: hand-tagged SQL resources unavailable: %s", error)
        tagged_vm_ids = set()
        limitations.append("Hand-tagged SQL servers could not be read; only Azure's own signals were used.")
    classifications = sqlw.classify_estate(rows, tagged_vm_ids)
    by_id = {row["resourceId"].lower(): row for row in rows}
    sql_ids = set(classifications)

    last_month_costs = LastMonthCosts(database)
    try:
        last_month = last_month_costs.lookup(sql_ids)
        lm_start, lm_end = last_month_costs.window
    except Exception as error:  # noqa: BLE001 - optional join
        _logger.warning("sql report: last-month costs unavailable: %s", error)
        last_month = None
        lm_start, lm_end = last_month_window(today)
        limitations.append("Last-month cost is unavailable.")

    rightsizing = _rightsizing_by_vm(database, limitations)
    disk_tiering = _disk_tiering_by_vm(database, limitations)
    on_hours = _on_hours_by_vm(database, today, limitations)
    month_start = today.replace(day=1)
    licence_mtd = _licence_charges(database, month_start, today + timedelta(days=1), limitations, "month to date")
    licence_last = _licence_charges(database, lm_start, month_start, limitations, "last month") if licence_mtd is not None else None

    dependencies_by_vm: Counter[str] = Counter()
    for key, classification in classifications.items():
        if classification["kind"] == "sql_vm_dependency":
            dependencies_by_vm[classification.get("sqlVmId") or ""] += 1
    databases_by_parent: Counter[str] = Counter()
    for key, classification in classifications.items():
        if classification["kind"] in ("arc_sql_database", "azure_sql_database"):
            databases_by_parent[classification.get("instanceId") or classification.get("serverId") or ""] += 1

    vms: list[dict[str, Any]] = []
    azure_sql: list[dict[str, Any]] = []
    arc_sql: list[dict[str, Any]] = []
    registrations: list[dict[str, Any]] = []
    dependency_cost: list[float | None] = []
    for key in sorted(classifications, key=lambda item: by_id[item]["name"].lower()):
        classification = classifications[key]
        row = by_id[key]
        kind = classification["kind"]
        if kind == "sql_vm":
            tags = sqlw.tags_of(row)
            auto_schedule = next((value for tag, value in tags.items() if tag.lower() == AUTO_SCHEDULE_TAG), "")
            hours = on_hours.get(key)
            item = _base_item(row, classification, last_month)
            item.update(
                {
                    "vmSize": classification.get("vmSize") or row.get("sku") or "",
                    "osType": classification.get("osType") or "",
                    "osLicence": classification.get("osLicence") or "",
                    "signals": list(classification.get("signals") or []),
                    "ruleReachable": bool(classification.get("ruleReachable")),
                    "registrationId": classification.get("registrationId") or "",
                    "powerState": normalize_power_state(classification.get("powerState")),
                    "rightsizing": rightsizing.get(key),
                    "diskTiering": disk_tiering.get(key),
                    "dependencies": dependencies_by_vm.get(key, 0),
                    "autoSchedule": auto_schedule or (hours or {}).get("autoSchedule", ""),
                    "onHours7d": (
                        {"days": hours["days"], "onHours": hours["onHours"], "coverageHours": hours["coverageHours"]}
                        if hours
                        else None
                    ),
                    "sqlLicenceM2DCost": _round((licence_mtd or {}).get(key, (None, ""))[0]) if licence_mtd is not None else None,
                    "sqlLicenceLastMonthCost": _round((licence_last or {}).get(key, (None, ""))[0]) if licence_last is not None else None,
                }
            )
            vms.append(item)
        elif kind == "sql_vm_registration":
            item = _base_item(row, classification, last_month)
            item["sqlVmId"] = classification.get("sqlVmId") or ""
            item["management"] = classification.get("management") or ""
            registrations.append(item)
        elif kind in ("azure_sql_server", "azure_sql_database", "azure_sql_managed_instance"):
            item = _base_item(row, classification, last_month)
            server_id = classification.get("serverId") or ""
            server = by_id.get(server_id)
            item.update(
                {
                    "sku": classification.get("sku") or "",
                    "tier": classification.get("tier") or "",
                    "objective": classification.get("objective") or "",
                    "status": classification.get("status") or "",
                    "serverId": server_id,
                    "serverName": server["name"] if server else (server_id.rsplit("/", 1)[-1] if server_id else ""),
                    "databases": databases_by_parent.get(key, 0) if kind != "azure_sql_database" else None,
                }
            )
            azure_sql.append(item)
        elif kind == "arc_sql_instance":
            item = _base_item(row, classification, last_month)
            host_id = classification.get("hostId") or ""
            host = by_id.get(host_id)
            item.update(
                {
                    "instanceName": classification.get("instanceName") or row["name"],
                    "hostId": host_id,
                    "hostName": host["name"] if host else (host_id.rsplit("/", 1)[-1] if host_id else ""),
                    "status": classification.get("status") or "",
                    "databases": databases_by_parent.get(key, 0),
                }
            )
            arc_sql.append(item)
        elif kind == "sql_vm_dependency":
            dependency_cost.append(row.get("mtdCost"))

    licence_mix = Counter(item["licence"] or sqlw.LICENCE_NOT_SET for item in vms)
    editions = Counter(item["edition"] or sqlw.EDITION_UNKNOWN for item in vms)
    windows_ahb = Counter(
        "enabled" if str(item["osLicence"]).lower().startswith("windows") else "notEnabled"
        for item in vms
        if str(item.get("osType") or "").lower() == "windows"
    )
    all_items = vms + azure_sql + arc_sql + registrations
    m2d_values = [item["actualM2DCost"] for item in all_items]
    cost = {
        "actualM2DCost": _sum_known(m2d_values),
        # Known figures with the unknowns counted, as month to date already
        # did. The old all-or-nothing sum hid a $25k August total because 3
        # of 159 resources had no figure (2026-09-19).
        "actualLastMonthCost": _sum_known(item["actualLastMonthCost"] for item in all_items),
        "m2dCostUnknownResources": sum(1 for value in m2d_values if value is None),
        "lastMonthCostUnknownResources": sum(1 for item in all_items if item["actualLastMonthCost"] is None),
        # The whole footprint: the SQL resources plus the disks and NICs
        # attached to the SQL VMs, which is what the bill shows for a SQL
        # server. Without it the page reported a third of the estate's spend.
        "allInM2DCost": round(_sum_known(m2d_values) + _sum_known(dependency_cost), 2),
        "actualMonthlyCostRunRate": _sum_known(item["actualMonthlyCostRunRate"] for item in all_items),
        "dependenciesM2DCost": _sum_known(dependency_cost),
        "mtdPeriodStart": min((item["mtdPeriodStart"] for item in all_items if item["mtdPeriodStart"]), default=None),
        "mtdPeriodEnd": max((item["mtdPeriodEnd"] for item in all_items if item["mtdPeriodEnd"]), default=None),
        "lastMonthStart": lm_start.isoformat(),
        "lastMonthEnd": lm_end.isoformat(),
        "byKind": {
            "sqlVms": _sum_known(item["actualM2DCost"] for item in vms),
            "azureSql": _sum_known(item["actualM2DCost"] for item in azure_sql),
            "arcSql": _sum_known(item["actualM2DCost"] for item in arc_sql),
        },
    }
    currencies = sorted({item["currency"] for item in all_items if item["currency"]})
    currency = currencies[0] if len(currencies) == 1 else ("Mixed" if currencies else "")
    if currency == "Mixed":
        limitations.append("SQL resources are billed in more than one currency; totals are labelled Mixed.")

    vm_keys = {item["resourceId"].lower() for item in vms}

    def licence_total(charges: dict[str, tuple[float, str]] | None) -> dict[str, Any] | None:
        if charges is None:
            return None
        attributed = round(sum(amount for key, (amount, _) in charges.items() if key in vm_keys), 2)
        other = round(sum(amount for key, (amount, _) in charges.items() if key not in vm_keys), 2)
        return {
            "attributedToSqlVms": attributed,
            "outsideSqlVms": other,
            "total": round(attributed + other, 2),
            "vmsCharged": sum(1 for key in charges if key in vm_keys),
            "currency": next((code for _, code in charges.values() if code), ""),
        }

    counts = Counter(classification["kind"] for classification in classifications.values())
    opportunities = _opportunities(database, sql_ids, limitations)
    virtual_tag = _virtual_tag_status(database, sql_ids, limitations)
    posture_section = _posture(
        database,
        sql_ids,
        [key for key, classification in classifications.items() if classification["kind"] == "azure_sql_server"],
        now,
        limitations,
    )
    utilization = _utilization(database, classifications, by_id, limitations)
    license_section = _license(database, classifications, limitations)
    protection = _protection([
        record for record in (posture_section.get("servers") or [])
        if isinstance(record, dict)
    ]) if isinstance(posture_section, dict) else {"summary": {}, "servers": []}
    vm_disks = _vm_disks(database, limitations)
    guest = _guest(database, limitations)
    if not any("imagePublisher" in str(row.get("raw_json") or "") for row in rows if row["resourceType"] == sqlw.VIRTUAL_MACHINE_TYPE) and vms:
        limitations.append(
            "Inventory was synced before the image and SQL registration fields were projected; "
            "VMs classify by registration link and name until the next inventory sync."
        )

    return {
        "reportId": REPORT_ID,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "asOf": today.isoformat(),
        "currency": currency,
        "counts": {
            "sqlVms": counts.get("sql_vm", 0),
            "sqlVmRegistrations": counts.get("sql_vm_registration", 0),
            "azureSqlServers": counts.get("azure_sql_server", 0),
            "azureSqlDatabases": counts.get("azure_sql_database", 0),
            "azureSqlManagedInstances": counts.get("azure_sql_managed_instance", 0),
            "arcSqlInstances": counts.get("arc_sql_instance", 0),
            "arcSqlDatabases": counts.get("arc_sql_database", 0),
            "dependencies": counts.get("sql_vm_dependency", 0),
            "total": len(classifications),
            "vmSignals": {
                "registration": sum(1 for item in vms if "registration" in item["signals"]),
                "image": sum(1 for item in vms if "image" in item["signals"]),
                "name": sum(1 for item in vms if "name" in item["signals"]),
                "tag": sum(1 for item in vms if "tag" in item["signals"]),
                "ruleReachable": sum(1 for item in vms if item["ruleReachable"]),
                "seedOnly": sum(1 for item in vms if not item["ruleReachable"]),
            },
        },
        "cost": cost,
        "licence": {
            "mix": {key: licence_mix.get(key, 0) for key in (sqlw.LICENCE_AHUB, sqlw.LICENCE_PAYG, sqlw.LICENCE_DR, sqlw.LICENCE_NOT_SET)},
            "windowsAhb": {"enabled": windows_ahb.get("enabled", 0), "notEnabled": windows_ahb.get("notEnabled", 0)},
            "sqlLicenceCharges": {
                "monthToDate": licence_total(licence_mtd),
                "lastMonth": licence_total(licence_last),
                "meterCategory": sqlw.SQL_LICENCE_METER_CATEGORY,
                "meterPattern": sqlw.SQL_LICENCE_METER_PATTERN,
            },
        },
        "editions": dict(sorted(editions.items())),
        "virtualTag": virtual_tag,
        "vms": vms,
        "registrations": registrations,
        "azureSql": azure_sql,
        "arcSql": arc_sql,
        "opportunities": opportunities,
        "opportunitySummary": {
            "count": len(opportunities),
            "open": sum(1 for item in opportunities if not item["acknowledgementStatus"]),
            "acknowledged": sum(1 for item in opportunities if item["acknowledgementStatus"]),
            "estimatedMonthlySavings": _sum_known(item["estimatedMonthlySavings"] for item in opportunities),
        },
        "posture": posture_section,
        "utilization": utilization,
        "license": license_section,
        "protection": protection,
        "vmDisks": vm_disks,
        "guest": guest,
        "limitations": limitations,
        "method": {
            "version": METHOD_VERSION,
            "classifier": (
                "A VM is SQL when it has a SqlVirtualMachine registration, a MicrosoftSQLServer "
                f"image, or a name matching {sqlw.SQL_NAME_PATTERN}. Azure SQL, SQL IaaS "
                "registrations and Arc SQL are SQL by resource type. Disks and NICs attached "
                "to a SQL VM are dependencies."
            ),
            "costs": (
                "Month to date is actual cost from the 1st to the latest finalized billed day; "
                "last month is the previous complete calendar month (null when not fully covered); "
                "run rate projects month to date over the month."
            ),
            "licenceCharges": (
                "FOCUS charges whose meter category is 'Virtual Machines Licenses' and whose "
                "meter names SQL Server; PAYG SQL VMs carry them and AHUB VMs do not."
            ),
            "onHours": f"Powered-on hours summed over the last {ON_HOURS_DAYS} complete days.",
            "posture": (
                f"Posture ({posture.METHOD_VERSION}): server exposure and identity from the last good "
                "flux-daily collection (Resource Graph plus ARM per server), Advisor recommendations of "
                f"every category on SQL resources, activity log over the last {posture.ACTIVITY_DAYS} days."
            ),
        },
    }
