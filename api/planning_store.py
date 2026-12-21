"""Fiscal planning domain extracted from the FluxDatabase facade (C4).

FluxDatabase inherits this mixin, so ``from api.database import FluxDatabase``
is unchanged. Covers the fiscal-year outlook and its configuration, planner-
entered planning assumptions, budget groups (lanes) and budget targets, and
the budget report. The method bodies moved verbatim from api/database.py;
``FY_VARIANCE_CAP_PERCENT`` stays on FluxDatabase and is reached through
``self``/``cls`` as before.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone  # noqa: F401 - verbatim bodies
from typing import Any
from uuid import uuid4

from .forecasting import forecast_daily_cost, forecast_fiscal_year

# Limitation text the outlook emits for subscriptions that need an admin;
# the executive workbook filters on this prefix (re-exported by api.database).
COVERAGE_ADMIN_LIMITATION_PREFIX = (
    "Cost-history collection needs administrator attention"
)


def utc_now():
    # Deferred: api.database imports this module at load time.
    from .database import utc_now as _utc_now
    return _utc_now()


class PlanningMixin:
    """Fiscal outlook, planning assumptions, budget groups and targets."""


    def fiscal_outlook_config(self) -> dict[str, Any]:
        with self.operational_connect(read_only=True) as db:
            row = db.execute(
                """
                SELECT fy_start_month, cost_type, growth_percent_monthly,
                       include_planned_savings, savings_ramp_months, notes,
                       updated_by, updated_at
                FROM fiscal_outlook_config WHERE id = 'default'
                """
            ).fetchone()
        if not row:
            return {
                "fyStartMonth": 7,
                "costType": "AmortizedCost",
                "growthPercentMonthly": 0.0,
                "includePlannedSavings": False,
                "savingsRampMonths": 3,
                "notes": "",
                "updatedBy": "",
                "updatedAt": None,
            }
        return {
            "fyStartMonth": int(row[0] or 7),
            "costType": str(row[1] or "AmortizedCost"),
            "growthPercentMonthly": float(row[2] or 0),
            "includePlannedSavings": bool(row[3]),
            "savingsRampMonths": int(row[4] or 0),
            "notes": str(row[5] or ""),
            "updatedBy": str(row[6] or ""),
            "updatedAt": (
                row[7].isoformat()
                if isinstance(row[7], datetime)
                else (str(row[7]) if row[7] else None)
            ),
        }

    def save_fiscal_outlook_config(
        self,
        *,
        fy_start_month: int,
        cost_type: str,
        growth_percent_monthly: float,
        include_planned_savings: bool,
        savings_ramp_months: int,
        notes: str,
        updated_by: str = "",
    ) -> dict[str, Any]:
        now = utc_now()
        with self.operational_connect() as db:
            db.execute("DELETE FROM fiscal_outlook_config WHERE id = 'default'")
            db.execute(
                """
                INSERT INTO fiscal_outlook_config (
                    id, fy_start_month, cost_type, growth_percent_monthly,
                    include_planned_savings, savings_ramp_months, notes,
                    updated_by, updated_at
                ) VALUES ('default', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    int(fy_start_month),
                    cost_type.strip(),
                    float(growth_percent_monthly),
                    bool(include_planned_savings),
                    int(savings_ramp_months),
                    notes.strip(),
                    updated_by.strip(),
                    now,
                ],
            )
            db.commit()
        return self.fiscal_outlook_config()

    def planning_assumptions(self) -> list[dict[str, Any]]:
        """Planner-entered savings/cost line items for the fiscal outlook.

        These are stated estimates -- decommission projects, licence
        changes, work that depends on manual effort -- owned in the app so
        the planner never has to edit an exported spreadsheet to direct the
        number. Each item carries its own enabled flag; ``includeInReports``
        controls whether it is listed on outbound exports.
        """
        with self.operational_connect(read_only=True) as db:
            rows = db.execute(
                """
                SELECT id, label, monthly_amount, direction,
                       include_in_reports, enabled, notes, position,
                       updated_by, updated_at
                FROM planning_assumptions ORDER BY position, label
                """
            ).fetchall()
        return [
            {
                "id": str(row[0]),
                "label": str(row[1]),
                "monthlyAmount": float(row[2] or 0),
                "direction": (
                    "cost" if str(row[3] or "").strip().lower() == "cost"
                    else "saving"
                ),
                "includeInReports": bool(row[4]),
                "enabled": bool(row[5]),
                "notes": str(row[6] or ""),
                "updatedBy": str(row[8] or ""),
                "updatedAt": (
                    row[9].isoformat()
                    if isinstance(row[9], datetime)
                    else (str(row[9]) if row[9] else None)
                ),
            }
            for row in rows
        ]

    def save_planning_assumptions(
        self, items: list[dict[str, Any]], updated_by: str = ""
    ) -> list[dict[str, Any]]:
        """Replace the assumption list wholesale, mirroring budget groups."""
        now = utc_now()
        with self.operational_connect() as db:
            db.execute("DELETE FROM planning_assumptions")
            for position, item in enumerate(items):
                db.execute(
                    """
                    INSERT INTO planning_assumptions (
                        id, label, monthly_amount, direction,
                        include_in_reports, enabled, notes, position,
                        updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        str(item.get("id") or "").strip() or str(uuid4()),
                        str(item.get("label") or "").strip(),
                        float(item.get("monthlyAmount") or 0),
                        (
                            "cost"
                            if str(item.get("direction") or "").strip().lower()
                            == "cost"
                            else "saving"
                        ),
                        bool(item.get("includeInReports", True)),
                        bool(item.get("enabled", True)),
                        str(item.get("notes") or "").strip(),
                        position,
                        updated_by.strip(),
                        now,
                    ],
                )
            db.commit()
        return self.planning_assumptions()

    def planning_assumptions_monthly_net(self) -> float:
        """Net monthly effect of enabled items: savings positive, costs negative."""
        return round(
            sum(
                (1 if item["direction"] == "saving" else -1)
                * item["monthlyAmount"]
                for item in self.planning_assumptions()
                if item["enabled"]
            ),
            2,
        )

    def _monthly_series(
        self,
        cost_type: str,
        currency: str,
        subscription_ids: list[str] | None = None,
    ) -> dict[date, float]:
        conditions = ["cost_type = ?"]
        params: list[Any] = [cost_type]
        if currency:
            conditions.append("currency = ?")
            params.append(currency)
        if subscription_ids is not None:
            if not subscription_ids:
                return {}
            placeholders = ", ".join("?" for _ in subscription_ids)
            conditions.append(f"subscription_id IN ({placeholders})")
            params.extend(value.lower() for value in subscription_ids)
        with self.connect(read_only=True) as db:
            rows = db.execute(
                f"""
                SELECT month, sum(amount) FROM monthly_cost_history
                WHERE {' AND '.join(conditions)}
                GROUP BY month ORDER BY month
                """,
                params,
            ).fetchall()
        return {row[0]: float(row[1] or 0) for row in rows}

    def _fy_current_month_estimate(
        self,
        cost_type: str,
        currency: str,
        months: dict[date, float],
        today: date,
        subscription_ids: list[str] | None = None,
    ) -> float | None:
        """Blend the collected month-to-date total with a daily remainder."""
        current_month = today.replace(day=1)
        month_to_date = months.get(current_month)
        conditions = ["cost_type = ?", "(? = '' OR currency = ?)"]
        params: list[Any] = [cost_type, currency, currency]
        if subscription_ids is not None:
            if not subscription_ids:
                return month_to_date
            placeholders = ", ".join("?" for _ in subscription_ids)
            conditions.append(f"subscription_id IN ({placeholders})")
            params.extend(value.lower() for value in subscription_ids)
        with self.connect(read_only=True) as db:
            daily_rows = db.execute(
                f"""
                SELECT usage_date, sum(amount) FROM daily_cost_history
                WHERE {' AND '.join(conditions)}
                GROUP BY usage_date ORDER BY usage_date
                """,
                params,
            ).fetchall()
        daily_series = {row[0]: float(row[1] or 0) for row in daily_rows}
        if month_to_date is None and daily_series:
            month_to_date = sum(
                amount
                for day, amount in daily_series.items()
                if day >= current_month
            )
        if month_to_date is None:
            return None
        next_month = (
            date(current_month.year + 1, 1, 1)
            if current_month.month == 12
            else date(current_month.year, current_month.month + 1, 1)
        )
        remaining_days = (next_month - today).days
        remainder = 0.0
        if remaining_days > 0 and daily_series:
            daily = forecast_daily_cost(
                daily_series,
                horizon_days=remaining_days + 2,
                as_of=today,
            )
            for point in daily.get("points") or []:
                point_date = date.fromisoformat(point["date"])
                if current_month <= point_date < next_month:
                    remainder += float(point["amount"])
        return float(month_to_date) + remainder

    def budget_groups(self) -> list[dict[str, Any]]:
        with self.operational_connect(read_only=True) as db:
            group_rows = db.execute(
                """
                SELECT id, name, annual_amount, currency, virtual_tag_key,
                       virtual_tag_value, updated_by, updated_at
                FROM budget_groups ORDER BY position, name
                """
            ).fetchall()
            member_rows = db.execute(
                "SELECT group_id, subscription_id FROM budget_group_members"
            ).fetchall()
        members: dict[str, list[str]] = {}
        for group_id, subscription_id in member_rows:
            members.setdefault(str(group_id), []).append(
                str(subscription_id)
            )
        return [
            {
                "id": str(row[0]),
                "name": str(row[1]),
                "annualAmount": float(row[2] or 0),
                "currency": str(row[3] or "USD"),
                "virtualTagKey": str(row[4] or ""),
                "virtualTagValue": str(row[5] or ""),
                "subscriptionIds": sorted(members.get(str(row[0]), [])),
                "updatedBy": str(row[6] or ""),
                "updatedAt": row[7].isoformat() if row[7] else None,
            }
            for row in group_rows
        ]

    def save_budget_groups(
        self, groups: list[dict[str, Any]], updated_by: str = ""
    ) -> list[dict[str, Any]]:
        """Upsert budget groups by stable id — no destructive full replace.

        Previous: DELETE all rows then re-insert. Retrying a timed-out save
        or a concurrent editor's new envelope could be wiped. Now: upsert
        each supplied envelope by id (INSERT ... ON CONFLICT(id) DO UPDATE),
        replace members only for ids in the payload, and delete only groups
        whose ids are absent from the payload (orphan prune). Empty payload
        is a deliberate clear-all (deleting all groups). Callers needing
        ETag/If-Match can add it at the HTTP layer, but the storage primitive
        is now idempotent and concurrent-safe on its own.
        """
        now = utc_now()
        # Normalise ids once — empty id gets a fresh uuid (caller omitted it).
        normalised: list[tuple[str, dict[str, Any]]] = []
        for group in groups:
            group_id = str(group.get("id") or "").strip() or str(uuid4())
            normalised.append((group_id, group))
        payload_ids = {gid for gid, _ in normalised}
        with self.operational_connect() as db:
            # Upsert each supplied group (idempotent on retry).
            for position, (group_id, group) in enumerate(normalised):
                db.execute(
                    """
                    INSERT INTO budget_groups (
                        id, name, annual_amount, currency, virtual_tag_key,
                        virtual_tag_value, position, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        annual_amount=excluded.annual_amount,
                        currency=excluded.currency,
                        virtual_tag_key=excluded.virtual_tag_key,
                        virtual_tag_value=excluded.virtual_tag_value,
                        position=excluded.position,
                        updated_by=excluded.updated_by,
                        updated_at=excluded.updated_at
                    """,
                    [
                        group_id,
                        str(group.get("name") or "").strip(),
                        float(group.get("annualAmount") or 0),
                        str(group.get("currency") or "USD").strip() or "USD",
                        str(group.get("virtualTagKey") or "").strip(),
                        str(group.get("virtualTagValue") or "").strip(),
                        position,
                        updated_by.strip(),
                        now,
                    ],
                )
                # Replace members only for this group (other groups untouched).
                db.execute("DELETE FROM budget_group_members WHERE group_id = ?", [group_id])
                for subscription_id in dict.fromkeys(
                    str(value).strip().lower()
                    for value in group.get("subscriptionIds") or []
                    if str(value).strip()
                ):
                    db.execute(
                        """
                        INSERT INTO budget_group_members (
                            group_id, subscription_id
                        ) VALUES (?, ?)
                        """,
                        [group_id, subscription_id],
                    )
            # Prune groups absent from payload (explicit delete).
            if payload_ids:
                placeholders = ", ".join("?" for _ in payload_ids)
                db.execute(f"DELETE FROM budget_group_members WHERE group_id NOT IN ({placeholders})", list(payload_ids))
                db.execute(f"DELETE FROM budget_groups WHERE id NOT IN ({placeholders})", list(payload_ids))
            elif not groups:
                # Caller sent [] — treat as explicit clear-all (existing
                # behaviour for empty payload). Without this, prune is a
                # no-op and old groups would survive a deliberate clear.
                db.execute("DELETE FROM budget_group_members")
                db.execute("DELETE FROM budget_groups")
            db.commit()
        return self.budget_groups()

    # Variance vs budget is pinned to this share of the annual envelope.
    # Flux has under a year of governed monthly history, so the projection's
    # error is wide enough that a raw variance can reach a quarter of the
    # budget -- a number nobody can plan against and which reads as a data
    # fault rather than a forecast. Planning agreed a fixed +/-10% band while
    # the history fills in; both figures are published (fyVarianceVsBudget is
    # the capped one, fyVarianceVsBudgetModelled the model's own) and every
    # surface that shows the capped figure says so. Raise or remove this once
    # there are twelve complete months behind the projection.
    FY_VARIANCE_CAP_PERCENT: float = 10.0

    @classmethod
    def _capped_budget_variance(
        cls, variance: float | None, fy_budget: float | None
    ) -> tuple[float | None, bool]:
        """Clamp a budget variance to the planning cap, preserving its sign."""
        if variance is None or not fy_budget:
            return variance, False
        cap = round(abs(fy_budget) * cls.FY_VARIANCE_CAP_PERCENT / 100, 2)
        if abs(variance) <= cap:
            return variance, False
        return (cap if variance > 0 else -cap), True

    def fiscal_year_outlook(self, as_of: date | None = None) -> dict[str, Any]:
        """Fiscal-year spend projection from governed monthly actuals.

        Monthly actuals come from monthly_cost_history. The in-progress
        month blends its collected month-to-date total with the daily
        forecaster's remainder so the FY total does not treat a half-elapsed
        month as a full one.
        """
        config = self.fiscal_outlook_config()
        cost_type = config["costType"]
        today = as_of or date.today()
        totals = self.monthly_cost_totals(cost_type)
        months = dict(totals["months"])
        current_estimate = self._fy_current_month_estimate(
            cost_type, totals["currency"], months, today
        )

        planned_available = self.planned_rightsizing_monthly_savings
        board_savings = (
            planned_available if config["includePlannedSavings"] else 0.0
        )
        # Manual assumptions are applied whenever their own enabled flag is
        # on: they exist precisely so the planner can direct the number
        # without a second, hidden toggle. The board-derived figure keeps
        # its existing opt-in.
        manual_items = self.planning_assumptions()
        manual_net = round(
            sum(
                (1 if item["direction"] == "saving" else -1)
                * item["monthlyAmount"]
                for item in manual_items
                if item["enabled"]
            ),
            2,
        )
        planned_savings = board_savings + manual_net

        outlook = forecast_fiscal_year(
            months,
            as_of=today,
            fy_start_month=config["fyStartMonth"],
            growth_percent_monthly=config["growthPercentMonthly"],
            planned_savings_monthly=planned_savings,
            savings_ramp_months=config["savingsRampMonths"],
            current_month_estimate=current_estimate,
        )
        # The scenario planner stacks levers on the projection before any
        # planned savings: the same forecast with none applied (pure, no
        # extra queries), plus every lever that could be switched on.
        baseline = (
            outlook
            if not planned_savings
            else forecast_fiscal_year(
                months,
                as_of=today,
                fy_start_month=config["fyStartMonth"],
                growth_percent_monthly=config["growthPercentMonthly"],
                planned_savings_monthly=0.0,
                savings_ramp_months=config["savingsRampMonths"],
                current_month_estimate=current_estimate,
            )
        )
        scenario_base = {
            "months": [
                {"month": item["month"], "status": item["status"], "amount": item["amount"]}
                for item in baseline["months"]
            ],
            "savingsRampMonths": int(config["savingsRampMonths"]),
            "levers": [
                {
                    "id": "rightsizing-board",
                    "label": "Right-sizing plan (primary board)",
                    "monthlySaving": round(planned_available, 2),
                    "enabled": bool(config["includePlannedSavings"]),
                    "source": "board",
                },
                *[
                    {
                        "id": f"assumption:{item['id']}",
                        "label": item["label"],
                        "monthlySaving": round(
                            (1 if item["direction"] == "saving" else -1)
                            * float(item["monthlyAmount"]),
                            2,
                        ),
                        "enabled": bool(item["enabled"]),
                        "source": "assumption",
                    }
                    for item in manual_items
                ],
            ],
        }

        budget_monthly = None
        for target in self.budget_targets():
            if target["scopeType"] == "estate":
                budget_monthly = float(target["monthlyAmount"])
                break
        fy_budget = (
            round(budget_monthly * 12, 2) if budget_monthly is not None else None
        )
        variance_raw = (
            round(outlook["fyTotal"] - fy_budget, 2)
            if fy_budget is not None
            else None
        )
        variance, variance_capped = self._capped_budget_variance(
            variance_raw, fy_budget
        )

        configured_items = [
            item
            for item in self.integration().get("subscriptions", [])
            if item.get("subscriptionId")
        ]
        configured_subscriptions = len(configured_items)
        # Two planes: monthly actuals live in the analytical DuckDB file, but
        # cost-history scope runs are operational state written to the
        # operational store (PostgreSQL in production). The DuckDB copy of
        # cost_history_scope_runs froze at the cutover, so each is read from
        # its own plane and merged here.
        with self.connect(read_only=True) as db:
            monthly_rows = db.execute(
                """
                SELECT lower(subscription_id) AS subscription_id,
                       count(DISTINCT month) AS history_months,
                       min(month) AS first_month,
                       max(month) AS last_month,
                       max(observed_at) AS observed_at
                FROM monthly_cost_history
                WHERE cost_type = ?
                GROUP BY lower(subscription_id)
                """,
                [cost_type],
            ).fetchall()
        with self.operational_connect(read_only=True) as db:
            scope_rows = db.execute(
                """
                SELECT subscription_id, status, row_count, status_code,
                       message, completed_at, retained_last_good
                FROM (
                    SELECT lower(subscription_id) AS subscription_id,
                           status, row_count, status_code, message,
                           retained_last_good,
                           completed_at, started_at,
                           row_number() OVER (
                               PARTITION BY lower(subscription_id)
                               ORDER BY started_at DESC
                           ) AS scope_rank
                    FROM cost_history_scope_runs
                    WHERE cost_type = ?
                ) AS ranked
                WHERE scope_rank = 1
                """,
                [cost_type],
            ).fetchall()
        monthly_by_subscription = {str(row[0]): row for row in monthly_rows}
        latest_scope_by_subscription = {str(row[0]): row for row in scope_rows}
        coverage_by_subscription = {}
        for subscription_id in {
            *monthly_by_subscription,
            *latest_scope_by_subscription,
        }:
            monthly = monthly_by_subscription.get(subscription_id)
            scope = latest_scope_by_subscription.get(subscription_id)
            coverage_by_subscription[subscription_id.lower()] = {
                "historyMonths": int((monthly[1] if monthly else 0) or 0),
                "firstMonth": monthly[2].isoformat() if monthly and monthly[2] else None,
                "lastMonth": monthly[3].isoformat() if monthly and monthly[3] else None,
                "observedAt": monthly[4].isoformat() if monthly and monthly[4] else None,
                "lastIngestionStatus": scope[1] if scope else None,
                "lastIngestionRowCount": int((scope[2] if scope else 0) or 0),
                "lastIngestionStatusCode": scope[3] if scope else None,
                "lastIngestionMessage": (scope[4] if scope else None) or "",
                "lastIngestionCompletedAt": (
                    scope[5].isoformat() if scope and scope[5] else None
                ),
                "retainedLastGood": bool(scope[6]) if scope else False,
            }
        coverage_details = []
        for item in configured_items:
            subscription_id = str(item["subscriptionId"]).lower()
            history = coverage_by_subscription.get(subscription_id)
            has_history = bool(history and history["historyMonths"] > 0)
            coverage_details.append({
                "subscriptionId": item["subscriptionId"],
                "label": item.get("label") or item["subscriptionId"],
                "status": "covered" if has_history else "no_monthly_history",
                **(history or {
                    "historyMonths": 0,
                    "firstMonth": None,
                    "lastMonth": None,
                    "observedAt": None,
                    "lastIngestionStatus": None,
                    "lastIngestionRowCount": 0,
                    "lastIngestionStatusCode": None,
                    "lastIngestionMessage": "No monthly cost history row exists for this subscription.",
                    "lastIngestionCompletedAt": None,
                    "retainedLastGood": False,
                }),
            })
        covered_subscriptions = sum(
            1 for item in coverage_details if item["status"] == "covered"
        )
        # A subscription without historical rows is not automatically an
        # accuracy incident.  New scopes and the normal Cost Management
        # finalization window are expected to be in that state briefly.  Only
        # a failed collection without retained history needs an administrator.
        for item in coverage_details:
            if item["status"] == "covered":
                item["coverageState"] = "covered"
                item["requiresAdminAction"] = False
            elif item["lastIngestionStatus"] == "failed" and not item["retainedLastGood"]:
                item["coverageState"] = "collection_failed"
                item["requiresAdminAction"] = True
            elif item["lastIngestionStatus"] in {"running", "queued"}:
                item["coverageState"] = "backfill_in_progress"
                item["requiresAdminAction"] = False
            else:
                item["coverageState"] = "awaiting_history"
                item["requiresAdminAction"] = False
        uncovered_subscriptions = [item for item in coverage_details if item["status"] != "covered"]
        critical_uncovered = [
            item for item in uncovered_subscriptions if item["requiresAdminAction"]
        ]

        # Every uncovered subscription is excluded from the outlook, so its
        # measured daily spend (from any governed source) is the outlook's
        # understatement. The executive workbook states this impact instead
        # of the operational warning below.
        measured_spend = self._measured_monthly_spend_by_subscription(
            [item["subscriptionId"] for item in uncovered_subscriptions]
        )
        for item in uncovered_subscriptions:
            item["measuredMonthlySpend"] = measured_spend.get(
                str(item["subscriptionId"]).lower(), 0.0
            )
        excluded_measured_monthly = round(
            sum(item["measuredMonthlySpend"] for item in uncovered_subscriptions),
            2,
        )

        limitations = []
        if (
            configured_subscriptions
            and critical_uncovered
        ):
            limitations.append(
                f"{COVERAGE_ADMIN_LIMITATION_PREFIX} for "
                f"{len(critical_uncovered)} configured subscription(s); "
                "those subscriptions are excluded from the outlook."
            )
        if totals["otherCurrencies"]:
            limitations.append(
                "Amounts in "
                + ", ".join(totals["otherCurrencies"])
                + " are excluded; the outlook covers the dominant currency "
                + "only."
            )
        if outlook["historyMonths"] < 12:
            limitations.append(
                f"{outlook['historyMonths']} complete months of history are "
                "available; seasonal comparison strengthens as Cost "
                "Management's thirteen-month window accumulates."
            )
        if variance_capped and variance_raw is not None and fy_budget:
            limitations.append(
                "Variance vs budget is published at the "
                f"{self.FY_VARIANCE_CAP_PERCENT:g}% planning cap. The model's "
                "own figure is "
                f"{'-' if variance_raw < 0 else '+'}"
                f"${abs(variance_raw):,.0f} against a "
                f"${fy_budget:,.0f} budget "
                f"({abs(variance_raw) / abs(fy_budget) * 100:.0f}% of it), "
                "which a projection built on "
                f"{outlook['historyMonths']} complete month(s) cannot carry. "
                "The cap is a deliberate planning convention, not a "
                "correction to the projection."
            )
        if board_savings > 0:
            limitations.append(
                "Projection subtracts the right-sizing plan's "
                "planner-entered reference savings; those are planning "
                "assumptions, not governed calculations."
            )
        applied_manual = [item for item in manual_items if item["enabled"]]
        if applied_manual:
            limitations.append(
                f"Projection includes {len(applied_manual)} manually "
                f"entered planning assumption(s) with a net effect of "
                f"${manual_net:,.0f}/month; these are stated estimates, "
                "not governed calculations."
            )

        return {
            **outlook,
            "costType": cost_type,
            "currency": totals["currency"] or "USD",
            "budgetMonthly": budget_monthly,
            "fyBudget": fy_budget,
            "fyVarianceVsBudget": variance,
            "fyVarianceVsBudgetModelled": variance_raw,
            "fyVarianceCapped": variance_capped,
            "fyVarianceCapPercent": self.FY_VARIANCE_CAP_PERCENT,
            "plannedSavingsMonthly": round(planned_available, 2),
            "planSavingsApplied": bool(
                config["includePlannedSavings"] and board_savings > 0
            ),
            "manualAssumptions": {
                "items": manual_items,
                "monthlyNet": manual_net,
                "applied": bool(applied_manual),
            },
            "scenarioBase": scenario_base,
            "subscriptionCoverage": {
                "covered": covered_subscriptions,
                "configured": configured_subscriptions,
                "details": coverage_details,
                "uncovered": uncovered_subscriptions,
                "excludedImpact": {
                    "count": len(uncovered_subscriptions),
                    "measuredMonthlySpend": excluded_measured_monthly,
                    "shareOfProjectedMonthly": (
                        round(
                            excluded_measured_monthly
                            / (outlook["fyTotal"] / 12),
                            4,
                        )
                        if outlook["fyTotal"]
                        else None
                    ),
                },
            },
            "groups": self._fiscal_group_lanes(
                config,
                cost_type,
                totals["currency"],
                today,
                planned_savings_monthly=planned_savings,
            ),
            "config": config,
            "limitations": limitations,
        }

    def _fiscal_group_lanes(
        self,
        config: dict[str, Any],
        cost_type: str,
        currency: str,
        today: date,
        planned_savings_monthly: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Per-group fiscal tracking against each group's annual envelope.

        Groups reuse the estate's growth assumption. Estate-level planned
        savings (the right-sizing plan plus manual planning assumptions)
        have no per-group attribution of their own, so each group carries
        a pro-rata share -- proportional to its share of the groups'
        combined projected remainder -- applied with the estate's savings
        ramp. Without the allocation the group variances reported
        pre-assumption spend while the estate outlook reported the
        adjusted total, and the two could not be reconciled (2026-08-11
        report feedback).
        """
        prepared = []
        for group in self.budget_groups():
            members = group["subscriptionIds"]
            tag_key = group.get("virtualTagKey") or ""
            tag_value = group.get("virtualTagValue") or ""
            if tag_key and tag_value:
                tagged = self.virtual_tag_report(
                    dimension=tag_key, value=tag_value, cost_type=cost_type,
                    currency=currency,
                )
                series = {
                    date.fromisoformat(str(row["month"]) + "-01"):
                    float(row["cost"])
                    for row in tagged["monthly"]
                }
                estimate = self._virtual_tag_current_month_estimate(
                    series, today
                )
            else:
                series = self._monthly_series(cost_type, currency, members)
                estimate = self._fy_current_month_estimate(
                    cost_type, currency, series, today, members
                )
            baseline = forecast_fiscal_year(
                series,
                as_of=today,
                fy_start_month=config["fyStartMonth"],
                growth_percent_monthly=config["growthPercentMonthly"],
                current_month_estimate=estimate,
            )
            prepared.append(
                (group, members, tag_key, tag_value, series, estimate, baseline)
            )

        total_remainder = sum(
            max(item[6]["fyTotal"] - item[6]["actualToDate"], 0.0)
            for item in prepared
        )

        lanes = []
        uncovered_by_lane: dict[str, list[str]] = {}
        for group, members, tag_key, tag_value, series, estimate, baseline in prepared:
            projection = baseline
            allocated = 0.0
            remainder = max(
                baseline["fyTotal"] - baseline["actualToDate"], 0.0
            )
            # A net planned cost (negative) is pro-rated the same way, so
            # the lanes still reconcile with the estate projection.
            if (
                planned_savings_monthly
                and total_remainder > 0
                and remainder > 0
            ):
                allocated = (
                    planned_savings_monthly * remainder / total_remainder
                )
                projection = forecast_fiscal_year(
                    series,
                    as_of=today,
                    fy_start_month=config["fyStartMonth"],
                    growth_percent_monthly=config["growthPercentMonthly"],
                    planned_savings_monthly=allocated,
                    savings_ramp_months=config["savingsRampMonths"],
                    current_month_estimate=estimate,
                )
            covered_ids = {
                str(member).lower()
                for member in self._group_covered_members(cost_type, members)
            }
            annual = float(group["annualAmount"])
            # Each lane is capped on its own envelope by the same rule as the
            # estate; capping only the estate would let the lanes add up to a
            # variance the headline denies.
            lane_variance_raw = round(projection["fyTotal"] - annual, 2)
            lane_variance, lane_capped = self._capped_budget_variance(
                lane_variance_raw, annual
            )
            lane = {
                "id": group["id"],
                "name": group["name"],
                "currency": group["currency"],
                "annualBudget": annual,
                "actualToDate": projection["actualToDate"],
                "fyTotal": projection["fyTotal"],
                "fyLower": projection["fyLower"],
                "fyUpper": projection["fyUpper"],
                "variance": lane_variance,
                "varianceModelled": lane_variance_raw,
                "varianceCapped": lane_capped,
                "status": projection["status"],
                "historyMonths": projection["historyMonths"],
                "memberCount": len(members),
                "coveredMembers": len(covered_ids),
                "allocatedSavingsMonthly": round(allocated, 2),
                "virtualTagKey": tag_key,
                "virtualTagValue": tag_value,
            }
            uncovered_by_lane[group["id"]] = [
                member
                for member in members
                if str(member).lower() not in covered_ids
            ]
            lanes.append(lane)

        # Members without monthly history contribute nothing to their lane;
        # any measured daily spend they carry is the lane's understatement.
        measured = self._measured_monthly_spend_by_subscription(
            [
                member
                for members in uncovered_by_lane.values()
                for member in members
            ]
        )
        for lane in lanes:
            lane["excludedMeasuredMonthly"] = round(
                sum(
                    measured.get(str(member).lower(), 0.0)
                    for member in uncovered_by_lane.get(lane["id"], [])
                ),
                2,
            )
        return lanes

    def _measured_monthly_spend_by_subscription(
        self, subscription_ids: list[str]
    ) -> dict[str, float]:
        """Monthly-run-rate estimate from daily history for the given subs.

        Used to quantify what an exclusion from the monthly outlook is
        actually worth. Sums the trailing 30 days of daily_cost_history per
        subscription and cost type, then keeps each subscription's largest
        cost-type total so Actual and Amortized rows for the same charges
        are never added together. Subscriptions with no daily rows simply
        do not appear -- their measured impact is zero.
        """
        unique_ids = sorted(
            {str(value).lower() for value in subscription_ids if value}
        )
        if not unique_ids:
            return {}
        placeholders = ", ".join("?" for _ in unique_ids)
        with self.connect(read_only=True) as db:
            rows = db.execute(
                f"""
                SELECT subscription_id,
                       max(total) AS monthly
                FROM (
                    SELECT lower(subscription_id) AS subscription_id,
                           cost_type,
                           SUM(amount) AS total
                    FROM daily_cost_history
                    WHERE usage_date >= current_date - INTERVAL 30 DAY
                      AND lower(subscription_id) IN ({placeholders})
                    GROUP BY 1, 2
                ) AS per_cost_type
                GROUP BY subscription_id
                """,
                unique_ids,
            ).fetchall()
        return {
            str(row[0]): round(float(row[1] or 0.0), 2) for row in rows
        }

    @staticmethod
    def _virtual_tag_current_month_estimate(
        series: dict[date, float], today: date
    ) -> float | None:
        """Calendar-normalize a tagged MTD balance without inventing days.

        Virtual-tag history is charge based and has no independent daily
        forecaster. Scale only through the as-of day; normal billing lag stays
        in the explicit coverage lineage instead of being counted as zero-cost
        future days.
        """
        current_month = today.replace(day=1)
        amount = series.get(current_month)
        if amount is None:
            return None
        days_in_month = calendar.monthrange(today.year, today.month)[1]
        # The tagged ledger is intentionally finalized through T-2, matching
        # the budget report. Dividing by the wall-clock day would count those
        # routine pending days as zero spend and materially understate MTD.
        observed_days = max(today.day - 2, 1)
        return round(float(amount) / observed_days * days_in_month, 2)

    def _group_covered_members(
        self, cost_type: str, subscription_ids: list[str]
    ) -> list[str]:
        if not subscription_ids:
            return []
        placeholders = ", ".join("?" for _ in subscription_ids)
        with self.connect(read_only=True) as db:
            rows = db.execute(
                f"""
                SELECT DISTINCT subscription_id FROM monthly_cost_history
                WHERE cost_type = ?
                  AND subscription_id IN ({placeholders})
                """,
                [cost_type, *[value.lower() for value in subscription_ids]],
            ).fetchall()
        return [str(row[0]) for row in rows]

    # ------------------------------------------------------------------
    # Right-sizing purchase plan (kanban board over live inventory).
    # Pseudo-buckets are stable keys, not rows in the buckets table.
    def budget_targets(self) -> list[dict[str, Any]]:
        with self.operational_connect(read_only=True) as db:
            rows = db.execute(
                """
                SELECT scope_type, scope_id, monthly_amount, currency,
                       updated_by, updated_at
                FROM budget_targets ORDER BY scope_type, scope_id
                """
            ).fetchall()
        return [
            {
                "scopeType": str(row[0]),
                "scopeId": str(row[1] or ""),
                "monthlyAmount": float(row[2]),
                "currency": str(row[3] or "USD"),
                "updatedBy": str(row[4] or ""),
                "updatedAt": row[5].isoformat() if row[5] else None,
            }
            for row in rows
        ]

    def save_budget_targets(
        self, targets: list[dict[str, Any]], updated_by: str = ""
    ) -> list[dict[str, Any]]:
        now = utc_now()
        with self.operational_connect() as db:
            db.execute("DELETE FROM budget_targets")
            for target in targets:
                db.execute(
                    """
                    INSERT INTO budget_targets (
                        scope_type, scope_id, monthly_amount, currency,
                        updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        target["scopeType"],
                        target.get("scopeId", ""),
                        float(target["monthlyAmount"]),
                        str(target.get("currency") or "USD").upper(),
                        updated_by,
                        now,
                    ],
                )
            db.commit()
        return self.budget_targets()

    def budget_report(self, *, as_of: date | None = None) -> dict[str, Any]:
        """Budget vs finalized actuals vs linear run-rate projection.

        The projection is a deliberately simple, labeled method: finalized
        month-to-date actual extrapolated by average daily spend across the
        remaining calendar days. Status thresholds: projected over budget is
        over; projected above 90% is at risk.
        """
        targets = self.budget_targets()
        if not targets:
            return {"configured": False, "targets": []}
        today = as_of or utc_now().date()
        month_start = today.replace(day=1)
        next_month = (month_start + timedelta(days=32)).replace(day=1)
        days_in_month = (next_month - month_start).days
        # Azure finalizes billing data 24-48 hours late. Anchoring the whole
        # month on that horizon (as before: month_start = horizon.replace(day=1))
        # rolled month_start back into the prior month on the 1st/2nd of a
        # month, silently reporting last month's near-complete totals as this
        # month's MTD against this month's targets (elapsed_days ~= days in
        # the prior month instead of ~0-1) -- the same first-of-month period
        # inversion fixed for cost_report in c617ca3. Anchor on the current
        # calendar month instead, and clamp the finalized horizon so it never
        # precedes month_start: before any day of this month is finalized,
        # there is honestly zero elapsed MTD data yet, not a full month of it.
        finalized_end = today - timedelta(days=2)
        end = finalized_end if finalized_end >= month_start else None
        elapsed_days = (end - month_start).days + 1 if end else 0
        rows = []
        if end:
            with self.connect(read_only=True) as db:
                rows = db.execute(
                    """
                    SELECT subscription_id, currency, COALESCE(SUM(amount), 0)
                    FROM daily_cost_history
                    WHERE cost_type = 'ActualCost'
                      AND usage_date BETWEEN ? AND ?
                    GROUP BY subscription_id, currency
                    """,
                    [month_start, end],
                ).fetchall()
        by_subscription = {
            (str(row[0]).lower(), str(row[1] or "")): float(row[2])
            for row in rows
        }
        estate_by_currency: dict[str, float] = {}
        for (_subscription_id, code), amount in by_subscription.items():
            estate_by_currency[code] = estate_by_currency.get(code, 0.0) + amount
        results = []
        for target in targets:
            if target["scopeType"] == "estate":
                mtd = estate_by_currency.get(target["currency"], 0.0)
            else:
                mtd = by_subscription.get(
                    (target["scopeId"].lower(), target["currency"]), 0.0
                )
            projected = mtd / elapsed_days * days_in_month if elapsed_days else 0.0
            budget = target["monthlyAmount"]
            burn = round(mtd / budget * 100, 1) if budget else None
            projected_pct = round(projected / budget * 100, 1) if budget else None
            status = "on_track"
            if elapsed_days and projected_pct is not None and projected_pct > 100:
                status = "over"
            elif elapsed_days and projected_pct is not None and projected_pct > 90:
                status = "at_risk"
            results.append(
                {
                    **target,
                    "mtdActual": round(mtd, 2),
                    "projectedMonthly": round(projected, 2),
                    "burnPercent": burn,
                    "projectedPercent": projected_pct,
                    "status": status,
                    "method": "linear run-rate projection over finalized days",
                }
            )
        return {
            "configured": True,
            "period": {
                "monthStart": month_start.isoformat(),
                "finalizedThrough": end.isoformat() if end else None,
                "daysInMonth": days_in_month,
                "elapsedFinalizedDays": elapsed_days,
            },
            "targets": results,
        }
