"""In-app alerts: what changed that someone should look at (F12).

Read-only digests over signals Flux already computes -- no new collection, no
outside notifications. Each kind yields at most a handful of alerts:

* **anomalies** -- cost anomalies from the last 7 days nobody has reviewed yet,
  as one digest;
* **stale sources** -- one alert per data source that is not current;
* **budget** -- the estate, and each budget group, projected over its
  fiscal-year budget.

Every alert id is derived from its content, so a browser that marked an alert
read sees it again only when something about it changes (a new anomaly, a
source's newer failure, a materially different overrun). A kind that fails to
compute is reported in ``errors`` and never hides the others. Unknown values
are skipped, never read as zero.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
from typing import Any, Callable

from .database import SnapshotUnavailableError

_logger = logging.getLogger(__name__)

ANOMALY_WINDOW_DAYS = 7
# A budget alert re-fires when the projected overrun moves by this much.
BUDGET_STEP = 1000.0


def _digest(parts: list[str]) -> str:
    return hashlib.sha1("|".join(sorted(parts)).encode("utf-8")).hexdigest()[:12]


def _money(amount: float, currency: str) -> str:
    symbol = "$" if (currency or "USD").upper() == "USD" else ""
    suffix = "" if symbol else f" {currency}"
    return f"{symbol}{amount:,.0f}{suffix}"


def anomaly_alerts(database: Any, *, latency_days: int) -> list[dict[str, Any]]:
    result = database.cost_anomalies(
        status="anomalous",
        window_days=ANOMALY_WINDOW_DAYS,
        latency_days=latency_days,
        limit=500,
        offset=0,
    )
    new = [item for item in result.get("items", []) if (item.get("reviewStatus") or "new") == "new"]
    if not new:
        return []
    high = [item for item in new if item.get("severity") == "high"]
    largest = max(new, key=lambda item: float(item.get("absoluteChange") or 0))
    name = largest.get("resourceName") or largest.get("serviceName") or largest.get("scopeId") or "a scope"
    change = largest.get("absoluteChange")
    detail = f"Largest: {name}"
    if change is not None:
        detail += f" +{_money(float(change), str(largest.get('currency') or 'USD'))} a day"
    detail += f". {len(high)} high, {len(new) - len(high)} medium, not yet reviewed."
    return [{
        "id": "anomalies:" + _digest([
            f"{item.get('scopeType')}:{item.get('scopeId')}:{item.get('evaluationDate')}" for item in new
        ]),
        "kind": "anomaly",
        "severity": "high" if high else "medium",
        "title": f"{len(new)} new cost anomal{'y' if len(new) == 1 else 'ies'} in the last {ANOMALY_WINDOW_DAYS} days",
        "detail": detail,
        "href": f"#/cost-anomalies?windowDays={ANOMALY_WINDOW_DAYS}",
        "observedAt": max(str(item.get("evaluatedAt") or "") for item in new) or None,
    }]


def stale_source_alerts(database: Any) -> list[dict[str, Any]]:
    alerts = []
    for source in database.source_freshness():
        if source.get("health") == "healthy":
            continue
        age = source.get("ageHours")
        message = source.get("lastAttemptMessage") or ""
        if not message:
            if source.get("observedAt") and age is not None:
                message = f"No update for {int(age)}h; expected within {source.get('staleAfterHours')}h."
            else:
                message = "No data has been collected yet."
        if source.get("retainedLastGood"):
            message += " Showing the last good data."
        alerts.append({
            "id": f"source:{source.get('source')}:{source.get('observedAt')}:{source.get('lastAttemptAt') or ''}",
            "kind": "stale-source",
            "severity": "high" if source.get("health") == "degraded" else "medium",
            "title": f"{source.get('label') or source.get('source')} is not current",
            "detail": message,
            "href": "#/overview",
            "observedAt": source.get("lastAttemptAt") or source.get("observedAt"),
        })
    return alerts


def budget_alerts(database: Any) -> list[dict[str, Any]]:
    outlook = database.fiscal_year_outlook()
    if not outlook.get("configured", True) or not outlook.get("fyBudget"):
        return []
    currency = str(outlook.get("currency") or "USD")
    alerts = []
    variance = outlook.get("fyVarianceVsBudget")
    if variance is not None and float(variance) > 0:
        alerts.append({
            "id": f"budget:estate:{round(float(variance) / BUDGET_STEP)}",
            "kind": "budget",
            "severity": "high",
            "title": f"Projected {_money(float(variance), currency)} over the fiscal-year budget",
            "detail": f"Budget {_money(float(outlook['fyBudget']), currency)}; the projection includes planned savings that are switched on.",
            "href": "#/reports?tab=planning",
            "observedAt": None,
        })
    for lane in outlook.get("groups") or []:
        lane_variance = lane.get("variance")
        if lane_variance is None or float(lane_variance) <= 0:
            continue
        lane_currency = str(lane.get("currency") or currency)
        alerts.append({
            "id": f"budget:{lane.get('id')}:{round(float(lane_variance) / BUDGET_STEP)}",
            "kind": "budget",
            "severity": "medium",
            "title": f"{lane.get('name')} projected {_money(float(lane_variance), lane_currency)} over budget",
            "detail": f"Budget {_money(float(lane.get('annualBudget') or 0), lane_currency)}, projected {_money(float(lane.get('fyTotal') or 0), lane_currency)}.",
            "href": "#/reports?tab=planning",
            "observedAt": None,
        })
    return alerts


def collect_alerts(database: Any, *, latency_days: int) -> dict[str, Any]:
    alerts: list[dict[str, Any]] = []
    errors: list[str] = []
    kinds: list[tuple[str, Callable[[], list[dict[str, Any]]]]] = [
        ("budget", lambda: budget_alerts(database)),
        ("anomalies", lambda: anomaly_alerts(database, latency_days=latency_days)),
        ("sources", lambda: stale_source_alerts(database)),
    ]
    for name, compute in kinds:
        try:
            alerts.extend(compute())
        except SnapshotUnavailableError:
            # Expected while the web boots and adopts its first snapshot: one
            # line, not a traceback per kind (sprint 2026-10-17 task 1.5).
            _logger.info("alerts: %s skipped, no analytics snapshot attached yet", name)
            errors.append(f"{name}: SnapshotUnavailableError")
        except Exception as error:  # noqa: BLE001 - one kind failing must not hide the rest
            _logger.warning("alerts: %s failed", name, exc_info=error)
            errors.append(f"{name}: {type(error).__name__}")
    order = {"high": 0, "medium": 1, "low": 2}
    alerts.sort(key=lambda item: order.get(item["severity"], 3))
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "alerts": alerts,
        "errors": errors,
    }
