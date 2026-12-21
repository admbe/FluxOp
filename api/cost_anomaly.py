from __future__ import annotations

from datetime import date, timedelta
from statistics import median
from typing import Mapping


METHOD_VERSION = "cost-seasonal-mad-v1"

#: Method version for the usage-vs-rate decomposition below. Bumped
#: independently so consumers can tell which attribution formula produced
#: the usage/rate split without re-reading the anomaly method version.
DECOMPOSITION_METHOD_VERSION = "cost-usage-rate-split-v1"


def evaluate_cost_series(
    amounts: Mapping[date, float],
    evaluation_date: date,
    *,
    minimum_history_days: int = 28,
    minimum_baseline_points: int = 4,
    baseline_weeks: int = 8,
    threshold_k: float = 3.5,
    minimum_increase: float = 10.0,
) -> dict[str, float | int | str | None]:
    """Evaluate a daily cost series against prior matching weekdays.

    Missing days after a scope first appears are treated as zero. This makes the
    comparison seasonal without pretending that a newly observed scope has a
    mature baseline.
    """
    normalized = {
        observed_date: float(amount or 0)
        for observed_date, amount in amounts.items()
        if observed_date <= evaluation_date
    }
    current = normalized.get(evaluation_date, 0.0)
    first_seen = min(normalized) if normalized else evaluation_date
    history_days = max((evaluation_date - first_seen).days, 0)
    baseline_dates = [
        evaluation_date - timedelta(days=7 * offset)
        for offset in range(1, max(baseline_weeks, 1) + 1)
        if evaluation_date - timedelta(days=7 * offset) >= first_seen
    ]
    baseline_values = [normalized.get(day, 0.0) for day in baseline_dates]
    previous_week = (
        normalized.get(evaluation_date - timedelta(days=7))
        if evaluation_date - timedelta(days=7) >= first_seen
        else None
    )

    result: dict[str, float | int | str | None] = {
        "status": "warming_up",
        "severity": "none",
        "currentAmount": current,
        "baselinePoints": len(baseline_values),
        "baselineMedian": None,
        "mad": None,
        "kScore": None,
        "previousWeekAmount": previous_week,
        "absoluteChange": None,
        "percentChange": None,
        "reason": (
            f"Baseline warming up: {history_days} of "
            f"{minimum_history_days} required history days."
        ),
        "methodVersion": METHOD_VERSION,
    }
    if (
        history_days < minimum_history_days
        or len(baseline_values) < minimum_baseline_points
    ):
        return result

    center = float(median(baseline_values))
    deviations = [abs(value - center) for value in baseline_values]
    mad = float(median(deviations))
    change = current - center
    percent_change = (change / center * 100) if center else None
    if mad > 0:
        k_score = 0.6745 * change / mad
    elif change > 0:
        k_score = threshold_k * 2
    else:
        k_score = 0.0

    anomalous = (
        current > 0
        and change >= minimum_increase
        and k_score >= threshold_k
        and (center == 0 or percent_change is None or percent_change >= 25)
    )
    severity = "none"
    if anomalous:
        severity = (
            "high"
            if k_score >= threshold_k * 2
            or change >= max(100.0, center)
            else "medium"
        )
    result.update(
        {
            "status": "anomalous" if anomalous else "normal",
            "severity": severity,
            "baselineMedian": center,
            "mad": mad,
            "kScore": k_score,
            "absoluteChange": change,
            "percentChange": percent_change,
            "reason": (
                (
                    f"Daily cost is {change:,.2f} above the "
                    f"{len(baseline_values)}-point matching-weekday median."
                )
                if anomalous
                else (
                    f"Daily cost is within the governed "
                    f"{len(baseline_values)}-point matching-weekday baseline."
                )
            ),
        }
    )
    return result


def decompose_cost_change(
    current_cost: float | None,
    previous_cost: float | None,
    current_quantity: float | None,
    previous_quantity: float | None,
) -> dict[str, float | str | None]:
    """Split a cost change into usage variance vs rate variance.

    Standard price-volume split with the rate leg evaluated at the new
    quantity so the two legs sum exactly to the cost change:

    - usage variance = (q1 - q0) * p0  (consumed more/less at old price)
    - rate variance  = (p1 - p0) * q1  (paid more/less per unit)

    where p0/p1 are the average unit prices (cost / quantity). Either
    quantity missing or zero means no unit-price basis exists and the
    driver is reported as ``unknown`` with both legs None — the caller
    keeps the cost-only view instead of inventing a split.

    A missing cost (None) is unknown, not zero: coercing an absent previous
    cost to 0 made the previous unit price 0 and attributed the whole current
    cost to a rate increase. Either cost missing reports ``unknown`` with
    basis ``no_cost``. A genuine 0.0 cost is still a real zero.
    """
    if current_cost is None or previous_cost is None:
        return {
            "usageVariance": None,
            "rateVariance": None,
            "quantityCurrent": current_quantity,
            "quantityPrevious": previous_quantity,
            "unitPriceCurrent": None,
            "unitPricePrevious": None,
            "driver": "unknown",
            "basis": "no_cost",
            "methodVersion": DECOMPOSITION_METHOD_VERSION,
        }
    change = float(current_cost) - float(previous_cost)
    if (
        current_quantity is None
        or previous_quantity is None
        or current_quantity <= 0
        or previous_quantity <= 0
    ):
        return {
            "usageVariance": None,
            "rateVariance": None,
            "quantityCurrent": current_quantity,
            "quantityPrevious": previous_quantity,
            "unitPriceCurrent": None,
            "unitPricePrevious": None,
            "driver": "unknown",
            "basis": "no_quantity",
            "methodVersion": DECOMPOSITION_METHOD_VERSION,
        }
    q0 = float(previous_quantity)
    q1 = float(current_quantity)
    p0 = float(previous_cost) / q0
    p1 = float(current_cost) / q1
    usage_variance = (q1 - q0) * p0
    rate_variance = (p1 - p0) * q1
    magnitude = abs(usage_variance) + abs(rate_variance)
    if magnitude <= 0:
        driver = "mixed" if change else "unknown"
    elif abs(usage_variance) / magnitude >= 2 / 3:
        driver = "usage"
    elif abs(rate_variance) / magnitude >= 2 / 3:
        driver = "rate"
    else:
        driver = "mixed"
    return {
        "usageVariance": usage_variance,
        "rateVariance": rate_variance,
        "quantityCurrent": q1,
        "quantityPrevious": q0,
        "unitPriceCurrent": p1,
        "unitPricePrevious": p0,
        "driver": driver,
        "basis": "focus_quantity",
        "methodVersion": DECOMPOSITION_METHOD_VERSION,
    }
