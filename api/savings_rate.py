"""Effective Savings Rate (ESR): the one definition every Flux surface uses.

The FinOps Foundation defines ESR as the share of the on-demand (list) price
an organization does not pay::

    ESR = 1 - effective cost / list cost

Both sides must describe the SAME charges -- the like-for-like set:

* usage charges only (FOCUS ``ChargeCategory = 'Usage'``). Commitment
  purchases, refunds, credits, adjustments and tax have no on-demand
  counterpart. A reservation purchase row carries billed and list cost while
  its effective cost is amortized onto usage rows, so counting it inflates
  the list side;
* only charges where BOTH ``ListCost`` and ``EffectiveCost`` are present and
  positive. Azure FOCUS exports write ``ListCost = 0`` -- not an empty cell --
  on charges with no published list rate (reservation-covered usage, unused
  commitment hours, many CSP lines). Trusting SQL NULL to drop those rows, as
  ``SUM(list_cost - effective_cost) / SUM(list_cost)`` did, subtracted their
  whole effective cost from the numerator while adding nothing to the
  denominator: the analytics canvas showed "-939.8%".

Coverage -- like-for-like effective cost over the effective cost of all
positive usage charges -- is disclosed beside the rate so a reader can weigh
it. The rate is withheld (``None`` with a reason), never clamped, when:

* like-for-like list cost is zero or below ``MIN_LIST_COST``
  (``no_list_price`` / ``list_too_small``);
* like-for-like effective cost is zero (``no_effective_cost``);
* coverage is below ``MIN_COVERAGE`` (``coverage_too_small``);
* effective cost exceeds ``MAX_EFFECTIVE_TO_LIST`` x list cost, i.e. ESR below
  -100% (``implausible``). On a like-for-like set that is not a price anyone
  pays; the two columns are on different bases (currency, unit, or a per-unit
  price beside an extended cost).

Paying somewhat above list (ESR between -100% and 0) is reported as is.
Unused commitment cost has no list price, so it sits outside the realized
rate; it surfaces as commitment utilization and waste instead.

The SQL fragments build the semantic-layer measures and the report queries;
:func:`like_for_like_esr` applies the same guards in Python. The same rule
and guards cover the other savings measures through
:func:`guarded_savings_sql`: total savings (list against effective cost, the
amount behind the rate), negotiated discount (list against contracted cost)
and commitment discount savings (contracted against effective cost). An
amount is therefore withheld exactly when the rate over the same rows is.
The commitment optimizer's contracted and list ESR use :func:`savings_rate`,
the same formula over a modeled baseline.
"""

from __future__ import annotations

from dataclasses import dataclass

# Like-for-like baseline (list or contracted cost, billing currency) below
# this is too little to compare.
MIN_LIST_COST = 1.0
# Like-for-like share of the compared usage spend below this is too little.
MIN_COVERAGE = 0.05
# Cost above this multiple of its baseline (ESR < -100%): mismatched bases.
MAX_EFFECTIVE_TO_LIST = 2.0


def like_for_like_sql(baseline: str, cost: str) -> str:
    """Usage charges on which both compared cost columns are positive."""
    return f"charge_category = 'Usage' AND {baseline} > 0 AND {cost} > 0"


def _sum_when(condition: str, column: str) -> str:
    return f"SUM(CASE WHEN {condition} THEN {column} ELSE 0 END)"


def guarded_savings_sql(
    baseline: str, cost: str, *, percent: bool = False
) -> str:
    """``baseline - cost`` over their like-for-like set, or NULL.

    Sums both columns over usage charges where both are positive and returns
    the currency difference -- or, with ``percent``, ``100 * (baseline -
    cost) / baseline``. NULL (withheld) unless the baseline is at least
    MIN_LIST_COST, the set covers at least MIN_COVERAGE of the usage spend in
    ``cost``, and ``cost`` is at most MAX_EFFECTIVE_TO_LIST x ``baseline``.
    There is no ELSE branch, so a failing or unknown guard can never fall
    through to a clamped number.
    """
    matched = like_for_like_sql(baseline, cost)
    base = _sum_when(matched, baseline)
    spent = _sum_when(matched, cost)
    eligible = _sum_when(f"charge_category = 'Usage' AND {cost} > 0", cost)
    value = (
        f"100.0 * ({base} - {spent}) / {base}"
        if percent
        else f"{base} - {spent}"
    )
    return (
        f"CASE WHEN {base} >= {MIN_LIST_COST}"
        f" AND {spent} >= {MIN_COVERAGE} * {eligible}"
        f" AND {spent} <= {MAX_EFFECTIVE_TO_LIST} * {base}"
        f" THEN {value} END"
    )


# Column predicates over FOCUS charge rows (focus_cost_current and views).
LIKE_FOR_LIKE_SQL = like_for_like_sql("list_cost", "effective_cost")
USAGE_SPEND_SQL = "charge_category = 'Usage' AND effective_cost > 0"

PRICED_LIST_COST_SQL = _sum_when(LIKE_FOR_LIKE_SQL, "list_cost")
PRICED_EFFECTIVE_COST_SQL = _sum_when(LIKE_FOR_LIKE_SQL, "effective_cost")
USAGE_SPEND_COST_SQL = _sum_when(USAGE_SPEND_SQL, "effective_cost")

COVERAGE_PERCENT_SQL = (
    f"100.0 * {PRICED_EFFECTIVE_COST_SQL}"
    f" / NULLIF({USAGE_SPEND_COST_SQL}, 0)"
)

# Effective savings rate: list against effective cost, as a percent.
ESR_PERCENT_SQL = guarded_savings_sql(
    "list_cost", "effective_cost", percent=True
)
# Total savings: the same list-against-effective comparison as an amount,
# so the dollar figure is withheld exactly when the rate is.
TOTAL_SAVINGS_SQL = guarded_savings_sql("list_cost", "effective_cost")
# Negotiated discount: list against contracted cost, as an amount.
NEGOTIATED_DISCOUNT_SQL = guarded_savings_sql("list_cost", "contracted_cost")
# Commitment discount savings: contracted against effective cost, an amount.
COMMITMENT_SAVINGS_SQL = guarded_savings_sql(
    "contracted_cost", "effective_cost"
)


@dataclass(frozen=True)
class SavingsRate:
    """A guarded ESR with the like-for-like sums it was computed from."""

    rate: float | None
    list_cost: float
    effective_cost: float
    coverage: float | None
    withheld: str | None

    @property
    def percent(self) -> float | None:
        return None if self.rate is None else round(self.rate * 100, 1)

    @property
    def coverage_percent(self) -> float | None:
        if self.coverage is None:
            return None
        return round(self.coverage * 100, 1)


def savings_rate(baseline: float, cost: float) -> float | None:
    """``1 - cost / baseline`` as a fraction; ``None`` without a baseline.

    The caller guarantees both figures cover the same charges or lines.
    """
    if baseline <= 0:
        return None
    return (baseline - cost) / baseline


def like_for_like_esr(
    list_cost: float,
    effective_cost: float,
    usage_spend: float | None = None,
) -> SavingsRate:
    """Guarded ESR from like-for-like sums (see the module docstring).

    ``list_cost`` and ``effective_cost`` must already be summed over the
    like-for-like charge set. ``usage_spend`` is the effective cost of all
    positive usage charges that set is drawn from; when it is unknown
    (``None``) coverage is unknown and only its guard is skipped.
    """
    listed = float(list_cost or 0.0)
    effective = float(effective_cost or 0.0)
    coverage = None
    if usage_spend is not None and usage_spend > 0:
        coverage = effective / float(usage_spend)
    withheld = None
    if listed <= 0:
        withheld = "no_list_price"
    elif listed < MIN_LIST_COST:
        withheld = "list_too_small"
    elif effective <= 0:
        withheld = "no_effective_cost"
    elif coverage is not None and coverage < MIN_COVERAGE:
        withheld = "coverage_too_small"
    elif effective > MAX_EFFECTIVE_TO_LIST * listed:
        withheld = "implausible"
    rate = None if withheld else savings_rate(listed, effective)
    return SavingsRate(rate, listed, effective, coverage, withheld)
