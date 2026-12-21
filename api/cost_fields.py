"""Cost fields named by what they hold: month-to-date, last month, run rate.

Field renames 2026-09
---------------------
A consumer reading ``actualMonthlyCost`` assumed a month's cost. It was a
month-to-date (M2D) sum until PR #23 turned it into a run rate, and the other
"monthly" names (``estimatedMonthlyCost``, ``amortizedMonthlyCost``, unit
economics ``monthlyCost``, allocation ``totalMonthlyCost``, the semantic
``estimated_monthly_cost``) still hold plain M2D amounts. Every consumer-facing
name now says which of three figures it carries:

``*M2DCost``
    Actual cost for the current calendar month, from the 1st to the latest
    finalized billed day (``mtdPeriodStart``/``mtdPeriodEnd``). The raw Cost
    Management ``MonthToDate`` amount in ``costs_current``.
``*LastMonthCost``
    Actual cost for the previous complete calendar month, summed from the
    governed ``daily_cost_history`` facts. ``None`` unless that month is fully
    covered for the resource's subscription and cost type (one row-bearing
    usage_date for every day of the month); a partial month would read as a
    cheap month.
``actualMonthlyCostRunRate``
    Projection: M2D x days in month / days observed (``api/valuation.py``).
    Unchanged value, unchanged name; ``actualMonthlyCostBasis`` explains it.

Old JSON keys stay for one release as deprecated aliases carrying the same
value (removed in the release after 2026-09; see docs/architecture.md):

======================= ==========================
old key                 new key
======================= ==========================
actualMonthlyCost       actualMonthlyCostRunRate
mtdActualCost           actualM2DCost
estimatedMonthlyCost    estimatedM2DCost
amortizedMonthlyCost    amortizedM2DCost
monthlyCost             m2dCost
totalMonthlyCost        totalM2DCost
untaggedMonthlyCost     untaggedM2DCost
uncoveredMonthlyCost    uncoveredM2DCost
coveredMonthlyCost      coveredM2DCost
======================= ==========================

Exports and the semantic views switch to the new names without aliases.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

import duckdb

ACTUAL = "ActualCost"
AMORTIZED = "AmortizedCost"

DEPRECATION_NOTE = (
    "Deprecated alias kept for one release (renamed 2026-09); read {new} instead."
)

M2D_DESCRIPTION = (
    "Actual cost for the current calendar month, from the 1st to the latest "
    "finalized billed day (see mtdPeriodStart/mtdPeriodEnd). Not a monthly cost."
)
LAST_MONTH_DESCRIPTION = (
    "Actual cost for the previous complete calendar month from the governed "
    "daily cost facts. Null when that month is not fully covered for the "
    "resource's subscription and cost type."
)
RUN_RATE_DESCRIPTION = (
    "Projected full-month cost: month-to-date cost x days in the month / days "
    "observed. A projection, not billed cost; actualMonthlyCostBasis explains it."
)

# OpenAPI route description shared by every endpoint that returns the cost
# fields; the routes return untyped dicts, so this is where the contract lives.
COST_FIELDS_OPENAPI_NOTE = (
    "Cost fields (renamed 2026-09): `*M2DCost` is actual cost for the current "
    "calendar month to the latest finalized billed day; `*LastMonthCost` is the "
    "previous complete calendar month (null when not fully covered); "
    "`actualMonthlyCostRunRate` is a projection (M2D x days in month / days "
    "observed). Deprecated aliases carrying the same values are kept for one "
    "release and removed after: `actualMonthlyCost` (= run rate), "
    "`mtdActualCost` (= `actualM2DCost`), `estimatedMonthlyCost` "
    "(= `estimatedM2DCost`), `amortizedMonthlyCost` (= `amortizedM2DCost`), "
    "`monthlyCost` (= `m2dCost`), `totalMonthlyCost` (= `totalM2DCost`)."
)

# Plain-language export headers for the renamed cost columns. Other columns
# keep their key names.
EXPORT_LABELS = {
    "actualM2DCost": "Actual cost (month to date)",
    "actualLastMonthCost": "Actual cost (last month)",
    "actualMonthlyCostRunRate": "Actual monthly run rate",
    "estimatedM2DCost": "Actual cost (month to date)",
    "estimatedLastMonthCost": "Actual cost (last month)",
    "amortizedM2DCost": "Amortized cost (month to date)",
    "amortizedLastMonthCost": "Amortized cost (last month)",
}


def last_month_window(reference: date) -> tuple[date, date]:
    """First and last day of the calendar month before ``reference``'s month."""
    end = reference.replace(day=1) - timedelta(days=1)
    return end.replace(day=1), end


class LastMonthCosts:
    """Per-resource cost for the previous complete calendar month.

    "Previous" is relative to the latest finalized billed day in
    ``costs_current`` (the end of the M2D window), so M2D and last month are
    always adjacent months even when the cost sync is behind; today's date is
    the fallback when no cost has been collected.

    A (subscription, cost type) is *covered* for the month when
    ``daily_cost_history`` holds rows for every day of it. Resources in a
    covered scope with no rows cost 0.00 that month; resources in an
    uncovered scope have no last-month figure (``None``).
    """

    def __init__(self, database: Any, reference: date | None = None) -> None:
        self._database = database
        self._reference = reference
        self._window: tuple[date, date] | None = None

    @property
    def window(self) -> tuple[date, date]:
        if self._window is None:
            reference = self._reference or self._latest_billed_day()
            self._window = last_month_window(reference)
        return self._window

    def _latest_billed_day(self) -> date:
        try:
            with self._database.connect(read_only=True) as db:
                row = db.execute(
                    "SELECT max(period_end) FROM costs_current WHERE cost_type = ?",
                    [ACTUAL],
                ).fetchone()
        except duckdb.Error:
            row = None
        value = row[0] if row else None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if value:
            return date.fromisoformat(str(value)[:10])
        return datetime.now(timezone.utc).date()

    def lookup(self, resource_ids: Iterable[str] | None = None) -> "LastMonthLookup":
        """Amounts for ``resource_ids`` (every resource when ``None``)."""
        ids = (
            None
            if resource_ids is None
            else sorted({str(item).lower() for item in resource_ids if item})
        )
        start, end = self.window
        if ids is not None and not ids:
            return LastMonthLookup(start, end, set(), {})
        days = (end - start).days + 1
        id_filter = "" if ids is None else "AND list_contains(?, lower(cost.resource_id))"
        params: list[Any] = [start, end, days, start, end]
        if ids is not None:
            params.append(ids)
        try:
            with self._database.connect(read_only=True) as db:
                covered_rows = db.execute(
                    """
                    SELECT subscription_id, cost_type
                    FROM daily_cost_history
                    WHERE usage_date BETWEEN ? AND ?
                    GROUP BY subscription_id, cost_type
                    HAVING count(DISTINCT usage_date) = ?
                    """,
                    [start, end, days],
                ).fetchall()
                amount_rows = db.execute(
                    f"""
                    WITH covered AS (
                        SELECT subscription_id, cost_type
                        FROM daily_cost_history
                        WHERE usage_date BETWEEN ? AND ?
                        GROUP BY subscription_id, cost_type
                        HAVING count(DISTINCT usage_date) = ?
                    )
                    SELECT lower(cost.resource_id), cost.cost_type, sum(cost.amount)
                    FROM daily_cost_history AS cost
                    JOIN covered
                      ON covered.subscription_id = cost.subscription_id
                     AND covered.cost_type = cost.cost_type
                    WHERE cost.usage_date BETWEEN ? AND ?
                      {id_filter}
                    GROUP BY 1, 2
                    """,
                    params,
                ).fetchall()
        except duckdb.Error:
            # A database without the history table (or a snapshot published
            # before it existed) has no last-month figure, not a crash.
            return LastMonthLookup(start, end, set(), {})
        covered = {(str(row[0]).lower(), str(row[1])) for row in covered_rows}
        amounts: dict[tuple[str, str], float] = {
            (str(row[0]), str(row[1])): round(float(row[2] or 0.0), 2)
            for row in amount_rows
        }
        return LastMonthLookup(start, end, covered, amounts)


class LastMonthLookup:
    def __init__(
        self,
        start: date,
        end: date,
        covered: set[tuple[str, str]],
        amounts: dict[tuple[str, str], float],
    ) -> None:
        self.start = start
        self.end = end
        self._covered = covered
        self._amounts = amounts

    def covered(self, subscription_id: Any, cost_type: str = ACTUAL) -> bool:
        return (str(subscription_id or "").lower(), cost_type) in self._covered

    def amount(
        self, resource_id: Any, subscription_id: Any, cost_type: str = ACTUAL
    ) -> float | None:
        if not self.covered(subscription_id, cost_type):
            return None
        return self._amounts.get((str(resource_id or "").lower(), cost_type), 0.0)


def _rewrite(item: dict[str, Any], specs: list[tuple[str, str, dict[str, Any]]]) -> None:
    """Rename keys in place, keeping position, with deprecated aliases last.

    Each spec is ``(old, new, following)``: ``new`` takes ``old``'s value and
    position, ``following`` keys are inserted right after it, and ``old`` is
    re-added at the end of the dict as a deprecated alias. Position matters:
    Ask Flux bounds tool output to an item's first 80 keys, so the meaningful
    names must sit where the old ones did and the aliases can fall off.
    """
    by_old = {old: (new, following) for old, new, following in specs}
    ordered: dict[str, Any] = {}
    for key, value in item.items():
        if key in by_old:
            new, following = by_old[key]
            ordered[new] = value
            ordered.update(following)
        elif key not in {new for _, new, _ in specs}:
            ordered[key] = value
    for old, new, _ in specs:
        if new in ordered:
            ordered[old] = ordered[new]
    item.clear()
    item.update(ordered)


def apply_run_rate_item_fields(
    items: list[dict[str, Any]], last_month: LastMonthCosts | None
) -> None:
    """Opportunity and fleet-telemetry items.

    ``actualMonthlyCost`` (a run rate since PR #23) becomes
    ``actualMonthlyCostRunRate``; ``mtdActualCost`` becomes ``actualM2DCost``
    and gains ``actualLastMonthCost`` beside it.
    """
    lookup = (
        last_month.lookup(item.get("resourceId") for item in items)
        if last_month is not None and items
        else None
    )
    for item in items:
        month = (
            lookup.amount(item.get("resourceId"), item.get("subscriptionId"))
            if lookup is not None
            else None
        )
        _rewrite(
            item,
            [
                ("actualMonthlyCost", "actualMonthlyCostRunRate", {}),
                ("mtdActualCost", "actualM2DCost", {"actualLastMonthCost": month}),
            ],
        )


def apply_inventory_item_fields(
    items: list[dict[str, Any]], last_month: LastMonthCosts | None
) -> None:
    """Inventory items: ``estimatedMonthlyCost``/``amortizedMonthlyCost`` hold
    month-to-date actual/amortized cost."""
    lookup = (
        last_month.lookup(item.get("resourceId") for item in items)
        if last_month is not None and items
        else None
    )
    for item in items:
        resource_id = item.get("resourceId")
        subscription_id = item.get("subscriptionId")
        actual = amortized = None
        if lookup is not None:
            actual = lookup.amount(resource_id, subscription_id, ACTUAL)
            amortized = lookup.amount(resource_id, subscription_id, AMORTIZED)
        _rewrite(
            item,
            [
                ("estimatedMonthlyCost", "estimatedM2DCost", {"estimatedLastMonthCost": actual}),
                ("amortizedMonthlyCost", "amortizedM2DCost", {"amortizedLastMonthCost": amortized}),
            ],
        )


def rename_m2d_keys(payload: dict[str, Any], renames: dict[str, str]) -> None:
    """Rename summary-level M2D keys in place, keeping the old keys as aliases."""
    _rewrite(payload, [(old, new, {}) for old, new in renames.items()])


def add_deprecated_aliases(payload: dict[str, Any], aliases: dict[str, str]) -> dict[str, Any]:
    """Append ``old: payload[new]`` for each ``old -> new`` alias; returns payload."""
    for old, new in aliases.items():
        if new in payload:
            payload[old] = payload[new]
    return payload


def apply_unit_economics_fields(
    report: dict[str, Any],
    resource_rows: list[tuple[Any, Any, Any]],
    unit_of: dict[str, str],
    last_month: LastMonthCosts | None,
) -> None:
    """Unit economics: ``monthlyCost`` -> ``m2dCost`` plus ``lastMonthCost``.

    ``resource_rows`` are ``(resource_id, subscription_id)`` for every
    resource the report attributed; ``unit_of`` maps lowercased resource id
    to its unit name (missing = unattributed). A unit's last-month cost is
    ``None`` when any of its resources sits in an uncovered scope, because a
    partial sum would read as a cheaper unit.
    """
    lookup = (
        last_month.lookup(row[0] for row in resource_rows)
        if last_month is not None and resource_rows
        else None
    )
    per_unit: dict[str, float | None] = {}
    total: float | None = 0.0
    for resource_id, subscription_id in resource_rows:
        amount = (
            lookup.amount(resource_id, subscription_id) if lookup is not None else None
        )
        total = None if total is None or amount is None else round(total + amount, 2)
        unit = unit_of.get(str(resource_id or "").lower())
        if unit is None:
            continue
        current = per_unit.get(unit, 0.0)
        per_unit[unit] = (
            None if current is None or amount is None else round(current + amount, 2)
        )
    for unit in report.get("units") or []:
        _rewrite(
            unit,
            [("monthlyCost", "m2dCost", {"lastMonthCost": per_unit.get(unit["name"])})],
        )
    summary = report.get("summary")
    if isinstance(summary, dict):
        _rewrite(summary, [("totalMonthlyCost", "totalM2DCost", {"totalLastMonthCost": total})])
