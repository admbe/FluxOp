"""The governed semantic layer: one place where Flux metrics are defined.

Historically every consumer -- overview cards, report builders, Ask Flux
tools, and the optional Rill project -- re-derived measures like "amortized
month-to-date" in its own SQL, and the definitions drifted. This module owns
those definitions:

- Each :class:`SemanticModel` is a governed flat view (``semantic_<name>``)
  over snapshot tables, with named dimensions and measures.
- ``create_semantic_views`` builds the views wherever analytics live: the
  mutable database at init/refresh time and every published snapshot
  candidate, so all consumers see identical definitions.
- ``build_semantic_query`` compiles a bounded query request (measures,
  dimensions, filters, time grain and range) into SQL using only registry
  names. Nothing caller-supplied is interpolated into SQL text; filter
  values travel as bind parameters. This is the same no-arbitrary-SQL
  contract the report catalog states.
- The Rill project under ``rill/`` is generated from this registry
  (``scripts/generate_rill_project.py``), so local exploration uses the
  same definitions rather than a hand-maintained mirror.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from . import savings_rate as esr
from .avd_guidance import category_case_sql


@dataclass(frozen=True)
class Dimension:
    name: str
    column: str
    description: str = ""


@dataclass(frozen=True)
class Measure:
    name: str
    expression: str
    description: str = ""
    format: str = "number"  # number | currency | percent
    higher_is: str = "neutral"  # good | bad | neutral


@dataclass(frozen=True)
class Column:
    """One physical view column, described for people and for NL-to-SQL.

    Dimensions and measures describe what the structured query builder may
    address; columns describe everything a handwritten or generated SELECT
    can read, so the model is not left guessing what ``amount`` or
    ``estimated_m2d_cost`` actually hold.
    """

    name: str
    description: str


@dataclass(frozen=True)
class SemanticModel:
    name: str
    display_name: str
    description: str
    sql: str
    grain: str
    requires: tuple[str, ...]
    dimensions: tuple[Dimension, ...]
    measures: tuple[Measure, ...]
    time_column: str | None = None
    # Days at the end of the timeline that are still filling at the source
    # (Cost Management ingestion runs ~24-48h behind). Queries without an
    # explicit end date exclude them so partial days never chart as a
    # cliff; passing an end date overrides deliberately.
    completeness_lag_days: int = 0
    # Filters applied when a query neither filters nor groups by the
    # dimension. Exists for dimensions whose members must never be summed
    # together (ActualCost + AmortizedCost charted as one ~2x total in
    # production); the safe basis is the default and the caller opts out by
    # addressing the dimension explicitly.
    default_filters: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Every physical column of the view, described. Optional per model; the
    # catalog and the NL-to-SQL prompt prefer it over the dimension list.
    columns: tuple[Column, ...] = ()
    # A dimension every row is repeated across (one row per virtual tag
    # dimension, for instance). Summing without filtering or grouping by it
    # multiplies totals, so the structured builder refuses such queries.
    partition_dimension: str | None = None
    # Model whose view answers "data through <date>" for this one. Set when
    # this view's own max(time_column) is an expensive join over the same
    # facts (the virtual tag spend view reads daily_cost_history).
    freshness_model: str | None = None

    @property
    def view_name(self) -> str:
        return f"semantic_{self.name}"

    def dimension(self, name: str) -> Dimension | None:
        return next((d for d in self.dimensions if d.name == name), None)

    def measure(self, name: str) -> Measure | None:
        return next((m for m in self.measures if m.name == name), None)


# The latest good AVD inventory's host pool names, for the avd_* models.
AVD_HOST_POOLS_CTE = (
    "WITH pools AS (\n"
    "    SELECT inventory.resource_id AS host_pool_id,\n"
    "           json_extract_string(inventory.record_json, '$.name') AS host_pool_name\n"
    "    FROM avd_inventory AS inventory\n"
    "    JOIN (\n"
    "        SELECT arg_max(run_id, collected_at) AS run_id FROM avd_source_runs\n"
    "        WHERE source = 'inventory' AND status IN ('succeeded', 'partial')\n"
    "    ) AS latest USING (run_id)\n"
    "    WHERE inventory.kind = 'host_pool'\n"
    ")\n"
)
AVD_ERROR_CATEGORY_SQL = category_case_sql("err.code_symbolic", "err.source", "err.service_error")

SEMANTIC_MODELS: tuple[SemanticModel, ...] = (
    SemanticModel(
        name="daily_cost",
        display_name="Daily cost",
        description=(
            "Governed daily Cost Management history by resource and service. "
            "Actual and amortized lines are separate cost types and must not "
            "be summed together."
        ),
        sql=(
            # Cost lines carry only the subscription GUID. Resolve the
            # friendly name the same way the rest of the application does,
            # falling back to the id so a subscription with no inventory
            # still reads as something rather than disappearing.
            "WITH names AS (\n"
            "    SELECT subscription_id,\n"
            "           any_value(NULLIF(subscription_name, '')) AS name\n"
            "    FROM resources_current GROUP BY subscription_id\n"
            ")\n"
            "SELECT cost.usage_date, cost.cost_type, cost.subscription_id,\n"
            "       COALESCE(names.name, cost.subscription_id)\n"
            "           AS subscription_name,\n"
            "       cost.resource_id, cost.service_name, cost.amount,\n"
            "       cost.currency, cost.source\n"
            "FROM daily_cost_history AS cost\n"
            "LEFT JOIN names USING (subscription_id)"
        ),
        grain="One row per resource, service, day, and cost type",
        requires=("daily_cost_history", "resources_current"),
        time_column="usage_date",
        completeness_lag_days=2,
        default_filters=(("cost_type", ("ActualCost",)),),
        columns=(
            Column("usage_date", "Day the cost was incurred (DATE)."),
            Column(
                "cost_type",
                "ActualCost (invoice basis) or AmortizedCost (reservations "
                "and savings plans spread over usage). Filter to exactly "
                "one; never add the two together.",
            ),
            Column("subscription_id", "Azure subscription GUID."),
            Column(
                "subscription_name",
                "Friendly subscription name; falls back to the GUID.",
            ),
            Column("resource_id", "Azure resource id the line is billed to."),
            Column("service_name", "Azure service (meter category)."),
            Column(
                "amount",
                "Cost in the line's currency. This is the governed spend "
                "fact every cost report reads.",
            ),
            Column("currency", "Billing currency. Never add across currencies."),
            Column("source", "Collector that produced the line."),
        ),
        dimensions=(
            Dimension("cost_type", "cost_type", "ActualCost or AmortizedCost"),
            Dimension(
                "subscription_name", "subscription_name",
                "Friendly subscription name; falls back to the id",
            ),
            Dimension("subscription_id", "subscription_id"),
            Dimension("service_name", "service_name"),
            Dimension("resource_id", "resource_id"),
            Dimension("currency", "currency"),
            Dimension("source", "source", "Collector that produced the line"),
        ),
        measures=(
            Measure(
                "total_cost",
                "SUM(amount)",
                "Cost within one explicit cost type and currency.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "average_daily_cost",
                "SUM(amount) / NULLIF(COUNT(DISTINCT usage_date), 0)",
                "Total cost divided by the number of observed days.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "distinct_resources",
                "COUNT(DISTINCT NULLIF(resource_id, ''))",
                "Resources with at least one cost line.",
            ),
            Measure("cost_rows", "COUNT(*)", "Underlying cost lines."),
        ),
    ),
    SemanticModel(
        name="focus_cost",
        display_name="FOCUS cost",
        description=(
            "FOCUS v1.0 charge lines from the Cost Management export: billed, "
            "effective, contracted, and list cost with commitment context."
        ),
        sql=(
            "SELECT charge_period_start, charge_period_end, billed_cost,\n"
            "       effective_cost, contracted_cost, list_cost,\n"
            "       billing_currency, charge_category, charge_frequency,\n"
            "       pricing_category, commitment_discount_category,\n"
            "       commitment_discount_type, service_category, service_name,\n"
            "       resource_id, resource_name, resource_type, resource_group,\n"
            "       subscription_id, subscription_name, provider_name,\n"
            "       region_name, sku_id, meter_category, meter_name\n"
            "FROM focus_cost_current"
        ),
        grain="One FOCUS charge line",
        requires=("focus_cost_current",),
        time_column="charge_period_start",
        completeness_lag_days=2,
        dimensions=(
            Dimension("charge_category", "charge_category"),
            Dimension("pricing_category", "pricing_category"),
            Dimension(
                "commitment_discount_category", "commitment_discount_category"
            ),
            Dimension("commitment_discount_type", "commitment_discount_type"),
            Dimension("service_category", "service_category"),
            Dimension("service_name", "service_name"),
            Dimension("subscription_name", "subscription_name"),
            Dimension("resource_group", "resource_group"),
            Dimension("resource_type", "resource_type"),
            Dimension("region_name", "region_name"),
            Dimension("billing_currency", "billing_currency"),
        ),
        measures=(
            Measure(
                "billed_cost",
                "SUM(billed_cost)",
                "Invoice-basis cost.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "effective_cost",
                "SUM(effective_cost)",
                "Amortized-basis cost with commitments spread.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "contracted_cost", "SUM(contracted_cost)", format="currency"
            ),
            Measure("list_cost", "SUM(list_cost)", format="currency"),
            Measure(
                "billed_vs_effective",
                "SUM(billed_cost - effective_cost)",
                "Positive when invoices front-load commitment purchases.",
                format="currency",
            ),
            Measure(
                "negotiated_discount",
                esr.NEGOTIATED_DISCOUNT_SQL,
                "Value of negotiated rates against list price, list minus "
                "contracted cost over like-for-like usage charges (both "
                "positive). Withheld as NULL, never clamped, when list cost "
                f"is under {esr.MIN_LIST_COST:g}, coverage of contracted "
                f"usage spend under {esr.MIN_COVERAGE:.0%} or contracted "
                f"cost exceeds {esr.MAX_EFFECTIVE_TO_LIST:g}x list.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "commitment_discount_savings",
                esr.COMMITMENT_SAVINGS_SQL,
                "Savings from reservations and savings plans against the "
                "negotiated rate, contracted minus effective cost over "
                "like-for-like usage charges (both positive). Withheld as "
                "NULL, never clamped, when contracted cost is under "
                f"{esr.MIN_LIST_COST:g}, coverage of usage spend under "
                f"{esr.MIN_COVERAGE:.0%} or effective cost exceeds "
                f"{esr.MAX_EFFECTIVE_TO_LIST:g}x contracted.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "total_savings",
                esr.TOTAL_SAVINGS_SQL,
                "List minus effective cost over like-for-like usage charges "
                "(both positive), the savings behind the effective savings "
                "rate. Withheld as NULL, never clamped, under the same "
                f"guards as the rate: list cost under {esr.MIN_LIST_COST:g}, "
                f"coverage under {esr.MIN_COVERAGE:.0%} or effective cost "
                f"exceeding {esr.MAX_EFFECTIVE_TO_LIST:g}x list.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "priced_list_cost",
                esr.PRICED_LIST_COST_SQL,
                "List (on-demand) cost of like-for-like usage charges, the "
                "effective savings rate denominator.",
                format="currency",
            ),
            Measure(
                "priced_effective_cost",
                esr.PRICED_EFFECTIVE_COST_SQL,
                "Effective cost of the same like-for-like usage charges, the "
                "effective savings rate numerator.",
                format="currency",
            ),
            Measure(
                "esr_coverage_percent",
                esr.COVERAGE_PERCENT_SQL,
                "Share of usage spend the effective savings rate covers "
                "(like-for-like effective cost over the effective cost of "
                "all usage charges).",
                format="percent",
                higher_is="good",
            ),
            Measure(
                "effective_savings_rate",
                esr.ESR_PERCENT_SQL,
                "FinOps ESR, 1 - effective / list over like-for-like usage "
                "charges (usage only, list and effective cost both "
                "positive). Withheld as NULL, never clamped, when list cost "
                f"is under {esr.MIN_LIST_COST:g}, coverage under "
                f"{esr.MIN_COVERAGE:.0%} or effective cost exceeds "
                f"{esr.MAX_EFFECTIVE_TO_LIST:g}x list.",
                format="percent",
                higher_is="good",
            ),
            Measure(
                "commitment_covered_cost",
                "SUM(CASE WHEN coalesce(commitment_discount_category, '')"
                " <> '' THEN effective_cost ELSE 0 END)",
                "Effective cost carrying a reservation or savings plan.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "on_demand_cost",
                "SUM(CASE WHEN coalesce(commitment_discount_category, '')"
                " = '' THEN effective_cost ELSE 0 END)",
                "Effective cost with no commitment discount applied.",
                format="currency",
            ),
            Measure(
                "commitment_coverage_percent",
                "100.0 * SUM(CASE WHEN"
                " coalesce(commitment_discount_category, '') <> ''"
                " THEN effective_cost ELSE 0 END)"
                " / NULLIF(SUM(effective_cost), 0)",
                "Share of effective cost covered by commitments.",
                format="percent",
                higher_is="good",
            ),
            Measure("charge_count", "COUNT(*)"),
            Measure(
                "resource_count", "COUNT(DISTINCT NULLIF(resource_id, ''))"
            ),
        ),
    ),
    SemanticModel(
        name="cost_anomalies",
        display_name="Cost anomalies",
        description=(
            "Daily anomaly evaluations against the governed baseline, by "
            "scope and severity."
        ),
        sql=(
            "WITH names AS (\n"
            "    SELECT subscription_id,\n"
            "           any_value(NULLIF(subscription_name, '')) AS name\n"
            "    FROM resources_current GROUP BY subscription_id\n"
            ")\n"
            "SELECT anomaly.evaluation_date, anomaly.evaluated_at,\n"
            "       anomaly.cost_type, anomaly.scope_type, anomaly.scope_id,\n"
            "       anomaly.subscription_id,\n"
            "       COALESCE(names.name, anomaly.subscription_id)\n"
            "           AS subscription_name,\n"
            "       anomaly.resource_id, anomaly.resource_name,\n"
            "       anomaly.resource_type, anomaly.resource_group,\n"
            "       anomaly.service_name, anomaly.current_amount,\n"
            "       anomaly.baseline_median, anomaly.absolute_change,\n"
            "       anomaly.percent_change, anomaly.severity,\n"
            "       anomaly.currency\n"
            "FROM cost_anomalies_current AS anomaly\n"
            "LEFT JOIN names USING (subscription_id)"
        ),
        grain="One anomaly evaluation",
        requires=("cost_anomalies_current", "resources_current"),
        time_column="evaluation_date",
        dimensions=(
            Dimension("severity", "severity"),
            Dimension("cost_type", "cost_type"),
            Dimension("scope_type", "scope_type"),
            Dimension("service_name", "service_name"),
            Dimension(
                "subscription_name", "subscription_name",
                "Friendly subscription name; falls back to the id",
            ),
            Dimension("subscription_id", "subscription_id"),
            Dimension("resource_group", "resource_group"),
        ),
        measures=(
            Measure("anomaly_count", "COUNT(*)", higher_is="bad"),
            Measure(
                "total_absolute_change",
                "SUM(absolute_change)",
                "Sum of spend movement versus baseline.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "current_total",
                "SUM(current_amount)",
                format="currency",
            ),
            Measure(
                "baseline_total",
                "SUM(baseline_median)",
                format="currency",
            ),
            Measure(
                "max_percent_change",
                "MAX(percent_change)",
                format="percent",
                higher_is="bad",
            ),
        ),
    ),
    SemanticModel(
        name="governance",
        display_name="Policy governance",
        description="Azure Policy compliance posture by assignment.",
        sql=(
            "SELECT observed_at, subscription_id, subscription_name,\n"
            "       assignment_id, assignment_name, evaluated_count,\n"
            "       compliant_count, non_compliant_count, exempt_count,\n"
            "       unknown_count, resource_count, definition_count\n"
            "FROM policy_posture_current"
        ),
        grain="One policy assignment posture row",
        requires=("policy_posture_current",),
        time_column=None,
        dimensions=(
            Dimension("subscription_name", "subscription_name"),
            Dimension("assignment_name", "assignment_name"),
        ),
        measures=(
            Measure("evaluated", "SUM(evaluated_count)"),
            Measure("compliant", "SUM(compliant_count)", higher_is="good"),
            Measure(
                "non_compliant", "SUM(non_compliant_count)", higher_is="bad"
            ),
            Measure("exempt", "SUM(exempt_count)"),
            Measure("unknown", "SUM(unknown_count)"),
            Measure(
                "compliance_percent",
                "100.0 * SUM(compliant_count) / "
                "NULLIF(SUM(evaluated_count), 0)",
                "Compliant share of evaluated resources.",
                format="percent",
                higher_is="good",
            ),
        ),
    ),
    SemanticModel(
        name="workload_optimization",
        display_name="Workload optimization",
        description=(
            "Governed opportunity valuations joined with confidence and "
            "current resource identity."
        ),
        sql=(
            "SELECT valuation.computed_at, valuation.resource_id,\n"
            "       resource.name AS resource_name, resource.resource_type,\n"
            "       resource.subscription_id, resource.subscription_name,\n"
            "       resource.resource_group, resource.region,\n"
            "       valuation.opportunity_type, valuation.source,\n"
            "       valuation.valuation_status, valuation.monthly_gross,\n"
            "       valuation.monthly_risk_adjusted, valuation.currency,\n"
            "       confidence.confidence_label,\n"
            "       date_diff('day', confidence.first_seen,\n"
            "                 confidence.last_seen) AS age_days\n"
            "FROM opportunity_valuation_current AS valuation\n"
            "LEFT JOIN opportunity_confidence_current AS confidence\n"
            "  ON confidence.resource_id = valuation.resource_id\n"
            " AND confidence.opportunity_type = valuation.opportunity_type\n"
            "LEFT JOIN resources_current AS resource\n"
            "  ON resource.resource_id = valuation.resource_id"
        ),
        grain="One valued opportunity per resource and type",
        requires=(
            "opportunity_valuation_current",
            "opportunity_confidence_current",
            "resources_current",
        ),
        time_column=None,
        dimensions=(
            Dimension("opportunity_type", "opportunity_type"),
            Dimension("valuation_status", "valuation_status"),
            Dimension("source", "source"),
            Dimension("subscription_name", "subscription_name"),
            Dimension("resource_group", "resource_group"),
            Dimension("resource_type", "resource_type"),
            Dimension("region", "region"),
            Dimension("confidence_label", "confidence_label"),
        ),
        measures=(
            Measure("opportunity_count", "COUNT(*)"),
            Measure(
                "monthly_gross",
                "SUM(monthly_gross)",
                "Gross monthly savings if every opportunity were actioned.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "monthly_risk_adjusted",
                "SUM(monthly_risk_adjusted)",
                "Savings weighted by confidence and risk.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "resource_count", "COUNT(DISTINCT NULLIF(resource_id, ''))"
            ),
            Measure(
                "average_age_days",
                "AVG(age_days)",
                "How long opportunities have been open.",
                higher_is="bad",
            ),
        ),
    ),
    SemanticModel(
        name="inventory",
        display_name="Inventory",
        description=(
            "Current Azure estate: every governed resource with its "
            "utilization and tagging posture. Not a spend source: its cost "
            "column is a directional enrichment estimate, so answer spend "
            "questions from semantic_daily_cost, semantic_focus_cost, or "
            "semantic_virtual_tag_spend."
        ),
        sql=(
            # estimated_monthly_cost holds a month-to-date amount, so the
            # view publishes it under its meaning (Field renames 2026-09,
            # api/cost_fields.py); no alias, the old column is gone.
            "SELECT resource_id, name, resource_type, subscription_id,\n"
            "       subscription_name, resource_group, region, sku,\n"
            "       cost_source, opportunity_kind, tags_json,\n"
            "       estimated_monthly_cost AS estimated_m2d_cost,\n"
            "       estimated_monthly_savings,\n"
            "       utilization_percent\n"
            "FROM resources_current"
        ),
        grain="One current resource",
        requires=("resources_current",),
        time_column=None,
        columns=(
            Column("resource_id", "Azure resource id."),
            Column("name", "Resource name."),
            Column(
                "resource_type",
                "Azure resource type, for example "
                "microsoft.compute/virtualmachines. Unrelated to Flux "
                "virtual tags.",
            ),
            Column("subscription_id", "Azure subscription GUID."),
            Column("subscription_name", "Friendly subscription name."),
            Column("resource_group", "Resource group."),
            Column("region", "Azure region."),
            Column("sku", "SKU or size."),
            Column("cost_source", "Where the cost estimate came from."),
            Column(
                "opportunity_kind",
                "Detected optimization opportunity, when any.",
            ),
            Column(
                "tags_json",
                "Native Azure tags as JSON. Flux virtual tags are in "
                "semantic_virtual_tag_assignments.",
            ),
            Column(
                "estimated_m2d_cost",
                "Directional month-to-date cost from the enrichment pipeline "
                "(1st of the month to the latest billed day). Not a monthly "
                "cost; never use it to report spend.",
            ),
            Column(
                "estimated_monthly_savings",
                "Directional savings attached to a detected opportunity.",
            ),
            Column(
                "utilization_percent",
                "Mean utilization where telemetry exists.",
            ),
        ),
        dimensions=(
            Dimension("resource_type", "resource_type"),
            Dimension("subscription_name", "subscription_name"),
            Dimension("resource_group", "resource_group"),
            Dimension("region", "region"),
            Dimension("sku", "sku"),
            Dimension("opportunity_kind", "opportunity_kind"),
        ),
        measures=(
            Measure("resource_count", "COUNT(*)"),
            Measure(
                "estimated_m2d_cost",
                "SUM(coalesce(estimated_m2d_cost, 0))",
                "Directional month-to-date enrichment estimate. Not a spend "
                "fact and not a monthly cost; use daily_cost.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "estimated_monthly_savings",
                "SUM(coalesce(estimated_monthly_savings, 0))",
                "Directional savings attached to detected opportunities.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "average_utilization",
                "AVG(utilization_percent)",
                "Mean utilization across resources with telemetry.",
                format="percent",
            ),
            Measure(
                "tagged_percent",
                "100.0 * COUNT(CASE WHEN"
                " coalesce(CAST(tags_json AS VARCHAR), '') NOT IN"
                " ('', '{}', 'null') THEN 1 END) / NULLIF(COUNT(*), 0)",
                "Share of resources carrying at least one tag.",
                format="percent",
                higher_is="good",
            ),
        ),
    ),
    SemanticModel(
        name="vm_utilization",
        display_name="VM utilization",
        description=(
            "Governed CPU telemetry summaries joined with resource "
            "identity: the evidence base for right-sizing."
        ),
        sql=(
            "SELECT summary.resource_id, summary.source,\n"
            "       summary.aggregation_method, summary.coverage_percent,\n"
            "       summary.average, summary.p95, summary.maximum,\n"
            "       resource.name AS resource_name,\n"
            "       resource.subscription_name, resource.resource_group,\n"
            "       resource.region, resource.sku\n"
            "FROM telemetry_metric_summaries_current AS summary\n"
            "LEFT JOIN resources_current AS resource\n"
            "  ON lower(resource.resource_id) = lower(summary.resource_id)\n"
            "WHERE lower(summary.metric) = 'percentage cpu'"
        ),
        grain="One CPU summary per resource and telemetry source",
        requires=(
            "telemetry_metric_summaries_current",
            "resources_current",
        ),
        time_column=None,
        dimensions=(
            Dimension("source", "source", "azure_monitor or logicmonitor"),
            Dimension("subscription_name", "subscription_name"),
            Dimension("resource_group", "resource_group"),
            Dimension("region", "region"),
            Dimension("sku", "sku"),
        ),
        measures=(
            Measure(
                "vm_count", "COUNT(DISTINCT lower(resource_id))",
                "VMs with a CPU summary from this source.",
            ),
            Measure(
                "average_cpu",
                "AVG(average)",
                "Mean of per-VM average CPU.",
                format="percent",
            ),
            Measure(
                "average_p95_cpu",
                "AVG(p95)",
                "Mean of per-VM p95 CPU -- the right-sizing signal.",
                format="percent",
            ),
            Measure("max_cpu", "MAX(maximum)", format="percent"),
            Measure(
                "average_coverage",
                "AVG(coverage_percent)",
                "How complete the observation window is.",
                format="percent",
                higher_is="good",
            ),
            Measure(
                "idle_vms",
                "COUNT(DISTINCT CASE WHEN p95 < 10 THEN"
                " lower(resource_id) END)",
                "VMs whose p95 CPU stays under 10%.",
                higher_is="bad",
            ),
        ),
    ),
    SemanticModel(
        name="commitments",
        display_name="Commitments",
        description=(
            "Purchased reservations with Azure's own 1/7/30-day "
            "utilization: whether what the plan bought is being used."
        ),
        sql=(
            "SELECT reservation_id, order_id, display_name, sku,"
            " resource_type, region, quantity, term, scope_type, state,"
            " expiry_date, utilization_1d, utilization_7d, utilization_30d"
            " FROM reservation_inventory_current"
        ),
        grain="One purchased reservation",
        requires=("reservation_inventory_current",),
        time_column=None,
        dimensions=(
            Dimension("sku", "sku"),
            Dimension("resource_type", "resource_type"),
            Dimension("region", "region"),
            Dimension("term", "term", "P1Y or P3Y"),
            Dimension("scope_type", "scope_type"),
            Dimension("state", "state"),
        ),
        measures=(
            Measure("reservation_count", "COUNT(*)"),
            Measure("total_quantity", "SUM(quantity)"),
            Measure(
                "average_utilization_7d",
                "AVG(utilization_7d)",
                "Azure-reported 7-day utilization of purchased capacity.",
                format="percent",
                higher_is="good",
            ),
            Measure(
                "average_utilization_30d",
                "AVG(utilization_30d)",
                format="percent",
                higher_is="good",
            ),
            Measure(
                "underused_reservations",
                "COUNT(CASE WHEN utilization_30d IS NOT NULL"
                " AND utilization_30d < 80 THEN 1 END)",
                "Reservations under 80% utilization over 30 days -- money "
                "already spent that workloads are not consuming.",
                higher_is="bad",
            ),
            Measure(
                "expiring_within_90d",
                "COUNT(CASE WHEN expiry_date IS NOT NULL AND expiry_date"
                " <= current_date + INTERVAL 90 DAY THEN 1 END)",
                "Reservations that need a renew-or-release decision soon.",
                higher_is="neutral",
            ),
        ),
    ),
    SemanticModel(
        name="commitment_recommendations",
        display_name="Commitment recommendations",
        description=(
            "Azure's reservation purchase recommendations per "
            "subscription, by SKU, term, and look-back window."
        ),
        sql=(
            "SELECT subscription_id, subscription_name, scope,"
            " resource_type, sku, region, term, look_back,"
            " recommended_quantity, cost_without_commitment,"
            " cost_with_commitment, net_savings"
            " FROM reservation_recommendations_current"
        ),
        grain="One recommendation per subscription, SKU, and term",
        requires=("reservation_recommendations_current",),
        time_column=None,
        dimensions=(
            Dimension("subscription_name", "subscription_name"),
            Dimension("scope", "scope", "Single or Shared"),
            Dimension("resource_type", "resource_type"),
            Dimension("sku", "sku"),
            Dimension("region", "region"),
            Dimension("term", "term"),
            Dimension("look_back", "look_back"),
        ),
        measures=(
            Measure("recommendation_count", "COUNT(*)"),
            Measure(
                "recommended_quantity", "SUM(recommended_quantity)"
            ),
            Measure(
                "net_savings",
                "SUM(net_savings)",
                "Azure's estimated savings over the recommendation term.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "cost_without_commitment",
                "SUM(cost_without_commitment)",
                "Projected on-demand cost over the term if nothing is "
                "purchased.",
                format="currency",
            ),
            Measure(
                "cost_with_commitment",
                "SUM(cost_with_commitment)",
                format="currency",
            ),
        ),
    ),
    SemanticModel(
        name="price_sheet",
        display_name="Price sheet",
        description=(
            "Negotiated unit prices from the Cost Management price sheet "
            "export: the audit-grade basis for savings versus market "
            "rates."
        ),
        sql=(
            "SELECT meter_id, meter_name, service_family, product, sku_id,"
            " unit_of_measure, price_type, unit_price, base_price,"
            " market_price, currency"
            " FROM price_sheet_current"
        ),
        grain="One priced meter",
        requires=("price_sheet_current",),
        time_column=None,
        dimensions=(
            Dimension("service_family", "service_family"),
            Dimension("price_type", "price_type"),
            Dimension("product", "product"),
            Dimension("unit_of_measure", "unit_of_measure"),
            Dimension("currency", "currency"),
        ),
        measures=(
            Measure(
                "meter_count", "COUNT(DISTINCT NULLIF(meter_id, ''))"
            ),
            Measure(
                "discounted_meters",
                "COUNT(CASE WHEN unit_price IS NOT NULL AND market_price"
                " IS NOT NULL AND unit_price < market_price THEN 1 END)",
                "Meters priced below market rate by the agreement.",
                higher_is="good",
            ),
            Measure(
                "average_discount_percent",
                "AVG(CASE WHEN market_price > 0 AND unit_price IS NOT NULL"
                " THEN 100.0 * (market_price - unit_price) / market_price"
                " END)",
                "Unweighted mean discount versus market price across "
                "priced meters -- directional, not spend-weighted.",
                format="percent",
                higher_is="good",
            ),
        ),
    ),
    SemanticModel(
        name="commitment_esr",
        display_name="Commitment ESR",
        description=(
            "Effective Savings Rate for reservation-covered VM usage, computed "
            "against the customer's negotiated on-demand price sheet. The FOCUS "
            "export does not populate list_cost on Committed (RI) rows, so ESR "
            "must use the price-sheet Consumption rate as the baseline. "
            "rate_source='price_sheet' where the negotiated rate is available; "
            "'retail_fallback' otherwise. AHUB/BYOL VMs surface their image_type "
            "as an informational column -- the price sheet rate already reflects "
            "BYOL vs non-BYOL pricing per meter."
        ),
        sql=(
            "WITH block_sizes AS (\n"
            "    SELECT DISTINCT unit_of_measure,\n"
            "        CAST(regexp_extract(unit_of_measure, '(\\d+)', 1) AS DOUBLE) AS block_size\n"
            "    FROM price_sheet_current\n"
            "    WHERE unit_of_measure ILIKE '%hour%'\n"
            "),\n"
            "price_rate AS (\n"
            "    SELECT meter_id, effective_date, unit_price,\n"
            "           bs.block_size,\n"
            "           unit_price / NULLIF(bs.block_size, 0) AS on_demand_hourly\n"
            "    FROM price_sheet_current ps\n"
            "    JOIN block_sizes bs ON ps.unit_of_measure = bs.unit_of_measure\n"
            "    WHERE ps.price_type = 'Consumption'\n"
            "),\n"
            "charge_effective AS (\n"
            "    SELECT fc.charge_id, fc.charge_period_start,\n"
            "           fc.meter_id, fc.meter_name,\n"
            "           fc.sku_id, fc.region_name,\n"
            "           fc.subscription_name, fc.service_name,\n"
            "           fc.resource_name, fc.resource_group,\n"
            "           fc.pricing_quantity,\n"
            "           COALESCE(\n"
            "               (SELECT pr.on_demand_hourly FROM price_rate pr\n"
            "                WHERE pr.meter_id = fc.meter_id\n"
            "                  AND try_strptime(pr.effective_date, '%m/%d/%Y %H:%M:%S') <= fc.charge_period_start\n"
            "                ORDER BY try_strptime(pr.effective_date, '%m/%d/%Y %H:%M:%S') DESC LIMIT 1),\n"
            "               (SELECT pr.on_demand_hourly FROM price_rate pr\n"
            "                WHERE pr.meter_id = fc.meter_id\n"
            "                ORDER BY try_strptime(pr.effective_date, '%m/%d/%Y %H:%M:%S') ASC LIMIT 1)\n"
            "           ) AS on_demand_rate,\n"            "           COALESCE(\n"
            "               TRY_CAST(json_extract_string(json_extract(fc.raw_json, '$.x_SkuDetails'), '$.x_EffectiveUnitPrice') AS DOUBLE),\n"
            "               fc.effective_cost / NULLIF(fc.pricing_quantity, 0)\n"
            "           ) AS effective_hourly,\n"
            "           COALESCE(\n"
            "               json_extract_string(json_extract(fc.raw_json, '$.x_SkuDetails'), '$.ImageType'),\n"
            "               'Unknown'\n"
            "           ) AS image_type,\n"
            "           fc.effective_cost, fc.billed_cost, fc.contracted_cost,\n"
            "           fc.commitment_discount_id, fc.commitment_discount_name\n"
            "    FROM focus_cost_current fc\n"
            "    WHERE fc.charge_category = 'Usage'\n"
            "      AND fc.pricing_category = 'Committed'\n"
            "      AND fc.service_name = 'Virtual Machines'\n"
            ")\n"
            "SELECT charge_id, charge_period_start,\n"
            "       meter_id, meter_name, sku_id, region_name,\n"
            "       subscription_name, service_name,\n"
            "       resource_name, resource_group,\n"
            "       pricing_quantity AS charged_hours,\n"
            "       on_demand_rate, effective_hourly, image_type,\n"
            "       CASE\n"
            "           WHEN on_demand_rate IS NULL THEN 'retail_fallback'\n"
            "           WHEN effective_hourly IS NULL THEN 'no_effective_rate'\n"
            "           ELSE 'price_sheet'\n"
            "       END AS rate_source,\n"
            "       CASE\n"
            "           WHEN on_demand_rate > 0 AND effective_hourly > 0\n"
            "           THEN ROUND(100.0 * (on_demand_rate - effective_hourly) / on_demand_rate, 2)\n"
            "           ELSE NULL\n"
            "       END AS esr_pct,\n"
            "       ROUND(pricing_quantity * (on_demand_rate - COALESCE(effective_hourly, 0)), 2)\n"
            "           AS savings_dollars,\n"
            "       ROUND(pricing_quantity * COALESCE(on_demand_rate, 0), 2)\n"
            "           AS on_demand_equivalent,\n"
            "       effective_cost, billed_cost,\n"
            "       commitment_discount_name\n"
            "FROM charge_effective\n"
        ),
        grain="One reservation-covered FOCUS charge line",
        requires=("focus_cost_current", "price_sheet_current"),
        time_column="charge_period_start",
        completeness_lag_days=2,
        dimensions=(
            Dimension("meter_name", "meter_name"),
            Dimension("sku_id", "sku_id"),
            Dimension("region_name", "region_name"),
            Dimension("subscription_name", "subscription_name"),
            Dimension("service_name", "service_name"),
            Dimension("rate_source", "rate_source", "price_sheet | retail_fallback | no_effective_rate"),
            Dimension("image_type", "image_type", "AHUB/BYOL indicator from x_SkuDetails.ImageType"),
            Dimension("commitment_discount_name", "commitment_discount_name"),
        ),
        measures=(
            Measure(
                "esr_pct", "AVG(esr_pct)",
                "Average per-row Effective Savings Rate (on_demand - effective)/on_demand x 100. Only populated where both rates exist.",
                format="percent", higher_is="good",
            ),
            Measure(
                "savings_dollars", "SUM(savings_dollars)",
                "Total realized savings vs on-demand list price.",
                format="currency", higher_is="good",
            ),
            Measure(
                "on_demand_equivalent", "SUM(on_demand_equivalent)",
                "What the covered usage would cost at on-demand rates.",
                format="currency", higher_is="bad",
            ),
            Measure(
                "charged_hours", "SUM(charged_hours)",
                "Total VM-hours covered by reservation discounts.",
                format="number", higher_is="neutral",
            ),
        ),
    ),
        SemanticModel(
            name="daily_cost_anomalies",
            display_name="Daily cost \u2014 anomaly signals",
            description=(
                "Windowed anomaly signals over daily cost history: 7-day mean, "
                "14-day stddev, z-score, and 28-day median. Pure snapshot "
                "SQL (no Python) so every consumer sees the same windows."
            ),
            sql=(
                "WITH daily AS (\n"
                "    SELECT usage_date, service_name, subscription_id AS subscription_name,\n"
                "           SUM(amount) AS daily_total\n"
                "    FROM daily_cost_history\n"
                "    WHERE cost_type = 'ActualCost'\n"
                "    GROUP BY 1,2,3\n"
                ")\n"
                "SELECT usage_date, service_name, subscription_name,\n"
                "       daily_total,\n"
                "       AVG(daily_total) OVER (PARTITION BY service_name ORDER BY usage_date ROWS BETWEEN 7 PRECEDING AND 1 PRECEDING) AS mean_7d,\n"
                "       STDDEV_POP(daily_total) OVER (PARTITION BY service_name ORDER BY usage_date ROWS BETWEEN 14 PRECEDING AND 1 PRECEDING) AS sigma_14d,\n"
                "       CASE WHEN STDDEV_POP(daily_total) OVER (PARTITION BY service_name ORDER BY usage_date ROWS BETWEEN 14 PRECEDING AND 1 PRECEDING) > 0\n"
                "            THEN (daily_total - AVG(daily_total) OVER (PARTITION BY service_name ORDER BY usage_date ROWS BETWEEN 7 PRECEDING AND 1 PRECEDING))\n"
                "                 / NULLIF(STDDEV_POP(daily_total) OVER (PARTITION BY service_name ORDER BY usage_date ROWS BETWEEN 14 PRECEDING AND 1 PRECEDING), 0)\n"
                "            ELSE 0 END AS z_score,\n"
                "       MEDIAN(daily_total) OVER (PARTITION BY service_name ORDER BY usage_date ROWS BETWEEN 28 PRECEDING AND 1 PRECEDING) AS median_28d,\n"
                "       daily_total - MEDIAN(daily_total) OVER (PARTITION BY service_name ORDER BY usage_date ROWS BETWEEN 28 PRECEDING AND 1 PRECEDING) AS drift_vs_median\n"
                "FROM daily\n"
            ),
            grain="daily cost line",
            requires=("daily_cost_history",),
            dimensions=(
                Dimension("service_name", "service_name", "Service"),
                Dimension("subscription_name", "subscription_name", "Subscription"),
            ),
            time_column="usage_date",
            completeness_lag_days=2,
            measures=(
                Measure("daily_total", "SUM(daily_total)", "Daily total.", format="currency", higher_is="bad"),
                Measure("z_score", "AVG(z_score)", "Mean z-score (7d mean / 14d sigma).", format="number", higher_is="bad"),
                Measure("drift_vs_median", "SUM(drift_vs_median)", "Sum drift vs 28-day median.", format="currency", higher_is="bad"),
                Measure("sigma_14d", "AVG(sigma_14d)", "Average 14-day sigma.", format="currency", higher_is="neutral"),
            ),
        ),
    SemanticModel(
        name="virtual_tag_assignments",
        display_name="Virtual tag assignments",
        description=(
            "Flux virtual tags on the current estate: for every active "
            "virtual tag dimension (department, application, cost center "
            "and the like), the value each resource carries and how it was "
            "assigned -- a rule, a manual or imported override, or a native "
            "Azure tag with the same key. Resources without a value read "
            "Unclassified. Precedence matches the virtual tag report (manual "
            "over imported over rule over native), evaluated when the "
            "analytics snapshot was built. 'Virtual tag' means these Flux "
            "dimensions, never a resource_type containing 'virtual'. No cost "
            "columns: use semantic_virtual_tag_spend for spend."
        ),
        sql=(
            "WITH resource AS (\n"
            "    SELECT lower(resource_id) AS resource_key, resource_id, name,\n"
            "           resource_type, subscription_id,\n"
            "           NULLIF(subscription_name, '') AS subscription_name,\n"
            "           resource_group, region\n"
            "    FROM resources_current\n"
            "    QUALIFY row_number() OVER (\n"
            "        PARTITION BY lower(resource_id) ORDER BY resource_id\n"
            "    ) = 1\n"
            ")\n"
            "SELECT resource.resource_id, resource.name AS resource_name,\n"
            "       resource.resource_type, resource.subscription_id,\n"
            "       COALESCE(resource.subscription_name,\n"
            "                resource.subscription_id) AS subscription_name,\n"
            "       resource.resource_group, resource.region,\n"
            "       dimension.dimension_key, dimension.dimension_name,\n"
            "       COALESCE(assignment.tag_value, 'Unclassified') AS tag_value,\n"
            "       CASE\n"
            "           WHEN assignment.assignment_source IS NULL THEN 'unclassified'\n"
            "           WHEN assignment.assignment_source IN ('rule', 'native')\n"
            "               THEN assignment.assignment_source\n"
            "           ELSE 'override'\n"
            "       END AS assignment_method,\n"
            "       COALESCE(assignment.assignment_source, 'unclassified')\n"
            "           AS assignment_source,\n"
            "       assignment.rule_id, assignment.rule_name,\n"
            "       dimension.evaluated_at\n"
            "FROM resource\n"
            "CROSS JOIN virtual_tag_dimensions_current AS dimension\n"
            "LEFT JOIN virtual_tag_resource_assignments_current AS assignment\n"
            "  ON assignment.resource_key = resource.resource_key\n"
            " AND assignment.dimension_key = dimension.dimension_key"
        ),
        grain="One row per current resource per active virtual tag dimension",
        requires=(
            "resources_current",
            "virtual_tag_dimensions_current",
            "virtual_tag_resource_assignments_current",
        ),
        time_column=None,
        partition_dimension="dimension_key",
        columns=(
            Column("resource_id", "Azure resource id (inventory casing)."),
            Column("resource_name", "Resource name."),
            Column("resource_type", "Azure resource type."),
            Column("subscription_id", "Azure subscription GUID."),
            Column(
                "subscription_name",
                "Friendly subscription name; falls back to the GUID.",
            ),
            Column("resource_group", "Resource group."),
            Column("region", "Azure region."),
            Column(
                "dimension_key",
                "Virtual tag dimension key, for example department. Every "
                "resource repeats once per dimension: always filter or "
                "group by it.",
            ),
            Column("dimension_name", "Display name of the dimension."),
            Column(
                "tag_value",
                "Value the resource carries for the dimension, or "
                "Unclassified when nothing assigns one.",
            ),
            Column(
                "assignment_method",
                "How the value was assigned: rule, override (manual or "
                "imported), native (an Azure tag with the dimension's key), "
                "or unclassified.",
            ),
            Column(
                "assignment_source",
                "Precise source: rule, manual, imported, native, or "
                "unclassified.",
            ),
            Column("rule_id", "Id of the winning rule when method is rule."),
            Column(
                "rule_name", "Name of the winning rule when method is rule."
            ),
            Column(
                "evaluated_at",
                "When the assignments were evaluated (snapshot build time).",
            ),
        ),
        dimensions=(
            Dimension(
                "dimension_key", "dimension_key",
                "Virtual tag dimension; filter or group by it",
            ),
            Dimension("dimension_name", "dimension_name"),
            Dimension("tag_value", "tag_value", "Assigned value or Unclassified"),
            Dimension(
                "assignment_method", "assignment_method",
                "rule, override, native, or unclassified",
            ),
            Dimension(
                "assignment_source", "assignment_source",
                "rule, manual, imported, native, or unclassified",
            ),
            Dimension("rule_name", "rule_name"),
            Dimension("resource_type", "resource_type"),
            Dimension("subscription_name", "subscription_name"),
            Dimension("resource_group", "resource_group"),
            Dimension("region", "region"),
        ),
        measures=(
            Measure(
                "resource_count",
                "COUNT(DISTINCT lower(resource_id))",
                "Resources in scope.",
            ),
            Measure(
                "classified_resources",
                "COUNT(DISTINCT CASE WHEN assignment_method <> 'unclassified'"
                " THEN lower(resource_id) END)",
                "Resources carrying a value for the dimension.",
                higher_is="good",
            ),
            Measure(
                "classified_percent",
                "100.0 * COUNT(DISTINCT CASE WHEN assignment_method <>"
                " 'unclassified' THEN lower(resource_id) END)"
                " / NULLIF(COUNT(DISTINCT lower(resource_id)), 0)",
                "Share of resources carrying a value for the dimension.",
                format="percent",
                higher_is="good",
            ),
        ),
    ),
    SemanticModel(
        name="virtual_tag_spend",
        display_name="Virtual tag spend",
        description=(
            "Governed daily cost facts (the same daily_cost_history the cost "
            "and virtual tag reports read) attributed to Flux virtual tag "
            "values. Actual and amortized cost are separate columns, so they "
            "are never added together. Every cost line repeats once per "
            "active virtual tag dimension with the value it resolves to for "
            "that dimension, or Unclassified, so a dimension's values always "
            "reconcile to total spend: always filter or group by "
            "dimension_key, and group or filter by currency. This is the view "
            "for any spend or cost question about virtual tags."
        ),
        sql=(
            "WITH resource AS (\n"
            "    SELECT lower(resource_id) AS resource_key, name,\n"
            "           resource_type, resource_group, region\n"
            "    FROM resources_current\n"
            "    QUALIFY row_number() OVER (\n"
            "        PARTITION BY lower(resource_id) ORDER BY resource_id\n"
            "    ) = 1\n"
            "),\n"
            "names AS (\n"
            "    SELECT subscription_id,\n"
            "           any_value(NULLIF(subscription_name, '')) AS name\n"
            "    FROM resources_current GROUP BY subscription_id\n"
            ")\n"
            "SELECT cost.usage_date,\n"
            "       CAST(date_trunc('month', cost.usage_date) AS DATE)\n"
            "           AS usage_month,\n"
            "       dimension.dimension_key, dimension.dimension_name,\n"
            "       COALESCE(assignment.tag_value, 'Unclassified') AS tag_value,\n"
            "       CASE\n"
            "           WHEN assignment.assignment_source IS NULL THEN 'unclassified'\n"
            "           WHEN assignment.assignment_source IN ('rule', 'native')\n"
            "               THEN assignment.assignment_source\n"
            "           ELSE 'override'\n"
            "       END AS assignment_method,\n"
            "       COALESCE(assignment.assignment_source, 'unclassified')\n"
            "           AS assignment_source,\n"
            "       assignment.rule_name,\n"
            "       cost.cost_type,\n"
            "       CASE WHEN cost.cost_type = 'ActualCost'\n"
            "            THEN cost.amount ELSE 0 END AS actual_cost,\n"
            "       CASE WHEN cost.cost_type = 'AmortizedCost'\n"
            "            THEN cost.amount ELSE 0 END AS amortized_cost,\n"
            "       cost.currency, cost.resource_id,\n"
            "       resource.name AS resource_name, resource.resource_type,\n"
            "       resource.resource_group, resource.region,\n"
            "       cost.subscription_id,\n"
            "       COALESCE(names.name, cost.subscription_id)\n"
            "           AS subscription_name,\n"
            "       cost.service_name,\n"
            "       dimension.evaluated_at\n"
            "FROM daily_cost_history AS cost\n"
            "CROSS JOIN virtual_tag_dimensions_current AS dimension\n"
            "LEFT JOIN virtual_tag_cost_assignments_current AS assignment\n"
            "  ON assignment.resource_key = COALESCE(lower(cost.resource_id), '')\n"
            " AND assignment.service_name = COALESCE(cost.service_name, '')\n"
            " AND assignment.dimension_key = dimension.dimension_key\n"
            "LEFT JOIN resource\n"
            "  ON resource.resource_key = lower(cost.resource_id)\n"
            "LEFT JOIN names ON names.subscription_id = cost.subscription_id\n"
            "WHERE cost.cost_type IN ('ActualCost', 'AmortizedCost')"
        ),
        grain=(
            "One row per daily cost line (resource, service, day, cost type)"
            " per active virtual tag dimension"
        ),
        requires=(
            "daily_cost_history",
            "resources_current",
            "virtual_tag_dimensions_current",
            "virtual_tag_cost_assignments_current",
        ),
        time_column="usage_date",
        completeness_lag_days=2,
        partition_dimension="dimension_key",
        freshness_model="daily_cost",
        columns=(
            Column("usage_date", "Day the cost was incurred (DATE)."),
            Column(
                "usage_month",
                "First day of the usage month (DATE), for monthly periods. "
                "The current month is month-to-date.",
            ),
            Column(
                "dimension_key",
                "Virtual tag dimension key, for example department. Every "
                "cost line repeats once per dimension: always filter or "
                "group by it, or totals multiply.",
            ),
            Column("dimension_name", "Display name of the dimension."),
            Column(
                "tag_value",
                "Virtual tag value the line resolves to for the dimension, "
                "or Unclassified when nothing assigns one.",
            ),
            Column(
                "assignment_method",
                "How the value was assigned: rule, override (manual or "
                "imported), native (an Azure tag with the dimension's key), "
                "or unclassified.",
            ),
            Column(
                "assignment_source",
                "Precise source: rule, manual, imported, native, or "
                "unclassified.",
            ),
            Column(
                "rule_name", "Name of the winning rule when method is rule."
            ),
            Column(
                "cost_type",
                "ActualCost or AmortizedCost; the line's amount is in the "
                "matching cost column and the other is 0.",
            ),
            Column(
                "actual_cost",
                "Actual (invoice-basis) cost of the line; 0 on amortized "
                "lines. Sum it on its own.",
            ),
            Column(
                "amortized_cost",
                "Amortized cost (commitments spread over usage) of the line; "
                "0 on actual lines. Showback default. Sum it on its own.",
            ),
            Column(
                "currency", "Billing currency. Never add across currencies."
            ),
            Column("resource_id", "Azure resource id the line is billed to."),
            Column(
                "resource_name",
                "Resource name from current inventory; null when the "
                "resource no longer exists.",
            ),
            Column("resource_type", "Azure resource type from inventory."),
            Column("resource_group", "Resource group from inventory."),
            Column("region", "Azure region from inventory."),
            Column("subscription_id", "Azure subscription GUID."),
            Column(
                "subscription_name",
                "Friendly subscription name; falls back to the GUID.",
            ),
            Column("service_name", "Azure service (meter category)."),
            Column(
                "evaluated_at",
                "When the assignments were evaluated (snapshot build time). "
                "Historical cost maps through current assignments.",
            ),
        ),
        dimensions=(
            Dimension(
                "dimension_key", "dimension_key",
                "Virtual tag dimension; filter or group by it",
            ),
            Dimension("dimension_name", "dimension_name"),
            Dimension("tag_value", "tag_value", "Assigned value or Unclassified"),
            Dimension(
                "assignment_method", "assignment_method",
                "rule, override, native, or unclassified",
            ),
            Dimension(
                "assignment_source", "assignment_source",
                "rule, manual, imported, native, or unclassified",
            ),
            Dimension("rule_name", "rule_name"),
            Dimension("currency", "currency", "Never add across currencies"),
            Dimension("service_name", "service_name"),
            Dimension("subscription_name", "subscription_name"),
            Dimension("resource_group", "resource_group"),
            Dimension("resource_type", "resource_type"),
            Dimension("region", "region"),
        ),
        measures=(
            Measure(
                "actual_cost",
                "SUM(actual_cost)",
                "Actual (invoice-basis) cost.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "amortized_cost",
                "SUM(amortized_cost)",
                "Amortized cost with commitments spread; the showback default.",
                format="currency",
                higher_is="bad",
            ),
            Measure(
                "classified_amortized_cost",
                "SUM(CASE WHEN assignment_method <> 'unclassified'"
                " THEN amortized_cost ELSE 0 END)",
                "Amortized cost carrying a value for the dimension.",
                format="currency",
                higher_is="good",
            ),
            Measure(
                "classified_percent",
                "100.0 * SUM(CASE WHEN assignment_method <> 'unclassified'"
                " THEN amortized_cost ELSE 0 END)"
                " / NULLIF(SUM(amortized_cost), 0)",
                "Share of amortized cost carrying a value for the dimension.",
                format="percent",
                higher_is="good",
            ),
            Measure(
                "resource_count",
                "COUNT(DISTINCT NULLIF(lower(resource_id), ''))",
                "Resources with at least one cost line.",
            ),
        ),
    ),
    SemanticModel(
        name="avd_connections",
        display_name="Virtual Desktop connections",
        description=(
            "One row per Azure Virtual Desktop connection attempt (WVDConnections with its sign-in "
            "checkpoints and network data), with the host pool's name. Sign-in, Group Policy and "
            "profile times are only set for full sign-ins (new_session)."
        ),
        sql=(
            AVD_HOST_POOLS_CTE
            + "SELECT CAST(timezone('UTC', conn.started_at) AS DATE) AS connection_date,\n"
            "       conn.started_at, conn.completed_at, conn.correlation_id, conn.user_name,\n"
            "       conn.host_pool_id, conn.session_host_name, conn.outcome,\n"
            "       conn.time_to_connect_ms, conn.logon_ms, conn.group_policy_ms,\n"
            "       conn.profile_load_ms, conn.new_session, conn.session_seconds,\n"
            "       conn.client_type, conn.client_version, conn.client_os,\n"
            "       conn.transport_type, conn.udp_type, conn.gateway_region,\n"
            "       conn.connection_type, conn.rtt_p50_ms, conn.bandwidth_p50_kbps,\n"
            "       conn.error_count, conn.first_error_symbolic,\n"
            "       COALESCE(pools.host_pool_name, regexp_extract(conn.host_pool_id, '[^/]+$'))\n"
            "           AS host_pool_name,\n"
            "       conn.session_seconds / 3600.0 AS session_hours\n"
            "FROM avd_connections AS conn\n"
            "LEFT JOIN pools USING (host_pool_id)"
        ),
        grain="One row per connection (correlation id)",
        requires=("avd_connections", "avd_inventory", "avd_source_runs"),
        time_column="connection_date",
        dimensions=(
            Dimension("host_pool_name", "host_pool_name"),
            Dimension("outcome", "outcome", "succeeded, failed or in_progress"),
            Dimension("session_host_name", "session_host_name"),
            Dimension("client_type", "client_type", "Remote Desktop client (Windows App, web, macOS...)"),
            Dimension("client_os", "client_os"),
            Dimension("transport_type", "transport_type", "TCP (WebSocket) or UDP"),
            Dimension("udp_type", "udp_type", "Shortpath, TURN relay or Multipath"),
            Dimension("gateway_region", "gateway_region", "AVD gateway region code (EUS, UKS...)"),
            Dimension("connection_type", "connection_type", "Desktop or RemoteApp"),
            Dimension("first_error_symbolic", "first_error_symbolic", "First error code on the connection"),
        ),
        measures=(
            Measure("connections", "COUNT(*)", "Connection attempts."),
            Measure(
                "failed_connections", "COUNT(*) FILTER (WHERE outcome = 'failed')",
                "Attempts that never reached the session host.", higher_is="bad",
            ),
            Measure(
                "success_rate",
                "100.0 * COUNT(*) FILTER (WHERE outcome = 'succeeded')"
                " / NULLIF(COUNT(*) FILTER (WHERE outcome IN ('succeeded', 'failed')), 0)",
                "Succeeded / (succeeded + failed); in-progress attempts are left out.",
                format="percent", higher_is="good",
            ),
            Measure("users", "COUNT(DISTINCT NULLIF(user_name, ''))", "Distinct users (UPN)."),
            Measure("session_hours", "SUM(session_hours)", "Connected hours."),
            Measure(
                "time_to_connect_p50_seconds", "quantile_cont(time_to_connect_ms, 0.5) / 1000.0",
                "Median time to connect (route, connect, sign-in to shell ready).", higher_is="bad",
            ),
            Measure(
                "time_to_connect_p95_seconds", "quantile_cont(time_to_connect_ms, 0.95) / 1000.0",
                "95th percentile time to connect.", higher_is="bad",
            ),
            Measure(
                "sign_in_p50_seconds", "quantile_cont(logon_ms, 0.5) FILTER (WHERE new_session) / 1000.0",
                "Median Windows sign-in time for full sign-ins.", higher_is="bad",
            ),
            Measure(
                "group_policy_p50_seconds", "quantile_cont(group_policy_ms, 0.5) FILTER (WHERE new_session) / 1000.0",
                "Median Group Policy processing time for full sign-ins.", higher_is="bad",
            ),
            Measure(
                "rtt_p50_ms", "quantile_cont(rtt_p50_ms, 0.5)",
                "Median of each connection's median round-trip time.", higher_is="bad",
            ),
            Measure(
                "udp_share",
                "100.0 * COUNT(*) FILTER (WHERE upper(transport_type) = 'UDP')"
                " / NULLIF(COUNT(*) FILTER (WHERE transport_type <> ''), 0)",
                "Share of connections that ran over UDP (RDP Shortpath / TURN).",
                format="percent", higher_is="good",
            ),
        ),
        columns=(
            Column("connection_date", "UTC date the attempt started."),
            Column("started_at", "When the attempt started (UTC)."),
            Column("completed_at", "When the connection ended; NULL while still connected."),
            Column("user_name", "The user's UPN."),
            Column("host_pool_id", "Host pool ARM id (lower case)."),
            Column("host_pool_name", "Host pool name."),
            Column("session_host_name", "Session host the connection landed on."),
            Column("outcome", "succeeded, failed or in_progress."),
            Column("time_to_connect_ms", "Time to connect in milliseconds (AVD Insights definition)."),
            Column("logon_ms", "Windows sign-in time in milliseconds (full sign-ins only)."),
            Column("group_policy_ms", "Group Policy client time in milliseconds (full sign-ins only)."),
            Column("profile_load_ms", "Profile load time in milliseconds."),
            Column("new_session", "TRUE for a full sign-in, FALSE for a reconnect to an existing session."),
            Column("session_seconds", "Connected seconds."),
            Column("session_hours", "Connected hours."),
            Column("client_type", "Remote Desktop client."),
            Column("client_version", "Client version."),
            Column("client_os", "Client operating system."),
            Column("transport_type", "TCP or UDP."),
            Column("udp_type", "Shortpath, TURN relay or Multipath."),
            Column("gateway_region", "AVD gateway region code."),
            Column("connection_type", "Desktop or RemoteApp."),
            Column("rtt_p50_ms", "The connection's median round-trip time (ms)."),
            Column("bandwidth_p50_kbps", "The connection's median estimated bandwidth (kbps)."),
            Column("error_count", "Errors on the connection."),
            Column("first_error_symbolic", "First error code on the connection."),
            Column("correlation_id", "AVD correlation id; joins avd_errors."),
        ),
    ),
    SemanticModel(
        name="avd_errors",
        display_name="Virtual Desktop errors",
        description=(
            "One row per Azure Virtual Desktop error (WVDErrors) with the host pool's name and the "
            "Flux error category (network, sign_in, profile, session_host, service, other) that "
            "the Diagnostics tab uses."
        ),
        sql=(
            AVD_HOST_POOLS_CTE
            + "SELECT CAST(timezone('UTC', err.occurred_at) AS DATE) AS error_date,\n"
            "       err.occurred_at, err.correlation_id, err.user_name, err.host_pool_id,\n"
            "       err.activity_type, err.source, err.code, err.code_symbolic,\n"
            "       err.message, err.service_error,\n"
            "       COALESCE(pools.host_pool_name, regexp_extract(err.host_pool_id, '[^/]+$'))\n"
            "           AS host_pool_name,\n"
            "       " + AVD_ERROR_CATEGORY_SQL + "\n"
            "           AS error_category\n"
            "FROM avd_errors AS err\n"
            "LEFT JOIN pools USING (host_pool_id)"
        ),
        grain="One row per error event",
        requires=("avd_errors", "avd_inventory", "avd_source_runs"),
        time_column="error_date",
        dimensions=(
            Dimension("error_category", "error_category", "network, sign_in, profile, session_host, service, other"),
            Dimension("code_symbolic", "code_symbolic", "Error code"),
            Dimension("source", "source", "Client, RDGateway, RDStack, RDBroker, RDAgent, FSLogix..."),
            Dimension("activity_type", "activity_type", "Connection, Feed, Management..."),
            Dimension("host_pool_name", "host_pool_name"),
            Dimension("service_error", "service_error", "TRUE when it happened inside the AVD service"),
        ),
        measures=(
            Measure("errors", "COUNT(*)", "Error events.", higher_is="bad"),
            Measure("users", "COUNT(DISTINCT NULLIF(user_name, ''))", "Distinct users affected.", higher_is="bad"),
            Measure("connections", "COUNT(DISTINCT NULLIF(correlation_id, ''))", "Connections with the error.", higher_is="bad"),
            Measure("codes", "COUNT(DISTINCT code_symbolic)", "Distinct error codes."),
        ),
        columns=(
            Column("error_date", "UTC date of the error."),
            Column("occurred_at", "When it happened (UTC)."),
            Column("user_name", "The user's UPN."),
            Column("host_pool_id", "Host pool ARM id (lower case)."),
            Column("host_pool_name", "Host pool name."),
            Column("activity_type", "Connection, Feed, Management..."),
            Column("code_symbolic", "Error code."),
            Column("code", "Numeric error code."),
            Column("message", "Error message as logged."),
            Column("source", "Component that raised it."),
            Column("service_error", "TRUE when it happened inside the AVD service."),
            Column("error_category", "Flux category (network, sign_in, profile, session_host, service, other)."),
            Column("correlation_id", "Connection correlation id; joins avd_connections."),
        ),
    ),
    SemanticModel(
        name="avd_host_hours",
        display_name="Virtual Desktop session host hours",
        description=(
            "One row per session host and hour from the AVD agent heartbeat (WVDAgentHealthStatus): "
            "whether it was available, how many sessions it carried, and its agent and OS versions."
        ),
        sql=(
            AVD_HOST_POOLS_CTE
            + "SELECT CAST(timezone('UTC', health.hour) AS DATE) AS health_date,\n"
            "       health.hour, health.host_pool_id, health.session_host_name,\n"
            "       health.unavailable_samples, health.max_active_sessions,\n"
            "       health.last_status, health.agent_version, health.os_version,\n"
            "       health.allow_new_sessions,\n"
            "       COALESCE(pools.host_pool_name, regexp_extract(health.host_pool_id, '[^/]+$'))\n"
            "           AS host_pool_name,\n"
            "       health.available_samples > 0 AS was_on,\n"
            "       health.max_active_sessions + health.max_inactive_sessions AS max_sessions\n"
            "FROM avd_host_health_hourly AS health\n"
            "LEFT JOIN pools USING (host_pool_id)"
        ),
        grain="One row per session host and hour",
        requires=("avd_host_health_hourly", "avd_inventory", "avd_source_runs"),
        time_column="health_date",
        dimensions=(
            Dimension("host_pool_name", "host_pool_name"),
            Dimension("session_host_name", "session_host_name"),
            Dimension("last_status", "last_status", "Agent status at the end of the hour"),
            Dimension("agent_version", "agent_version"),
            Dimension("os_version", "os_version"),
        ),
        measures=(
            Measure("hosts", "COUNT(DISTINCT session_host_name)", "Session hosts reporting."),
            Measure("host_hours_on", "COUNT(*) FILTER (WHERE was_on)", "Host-hours with an available heartbeat."),
            Measure(
                "idle_host_hours", "COUNT(*) FILTER (WHERE was_on AND max_sessions = 0)",
                "Host-hours on with no session at all.", higher_is="bad",
            ),
            Measure(
                "unavailable_host_hours", "COUNT(*) FILTER (WHERE unavailable_samples > 0)",
                "Host-hours with at least one unavailable heartbeat.", higher_is="bad",
            ),
            Measure("peak_sessions", "MAX(max_sessions)", "Most sessions on one host in one hour."),
        ),
        columns=(
            Column("health_date", "UTC date."),
            Column("hour", "Hour (UTC)."),
            Column("host_pool_id", "Host pool ARM id (lower case)."),
            Column("host_pool_name", "Host pool name."),
            Column("session_host_name", "Session host."),
            Column("was_on", "TRUE when the host sent an available heartbeat in the hour."),
            Column("max_sessions", "Most active + disconnected sessions in the hour."),
            Column("max_active_sessions", "Most active sessions in the hour."),
            Column("unavailable_samples", "Heartbeats in the hour that reported the host unavailable."),
            Column("last_status", "Agent status at the end of the hour."),
            Column("agent_version", "AVD agent version."),
            Column("os_version", "Operating system version."),
            Column("allow_new_sessions", "FALSE when the host is in drain mode."),
        ),
    ),
)


def find_model(name: str) -> SemanticModel | None:
    return next((m for m in SEMANTIC_MODELS if m.name == name), None)


def create_semantic_views(connection: Any) -> list[str]:
    """Create every semantic view whose source tables exist.

    Idempotent (CREATE OR REPLACE) and safe on older databases: a model
    whose sources are missing is skipped rather than failing the caller,
    because snapshot files predating a source table must still publish.
    """
    available = {
        str(row[0])
        for row in connection.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    created: list[str] = []
    for model in SEMANTIC_MODELS:
        if any(required not in available for required in model.requires):
            continue
        connection.execute(
            f"CREATE OR REPLACE VIEW {model.view_name} AS\n{model.sql}"
        )
        created.append(model.view_name)
    return created


def semantic_catalog() -> dict[str, Any]:
    """The registry as governed metadata for the UI, API, and AI."""
    return {
        "contract": (
            "Queries may reference only the models, dimensions, and "
            "measures listed here; arbitrary SQL is not accepted."
        ),
        "models": [
            {
                "name": model.name,
                "displayName": model.display_name,
                "description": model.description,
                "grain": model.grain,
                "timeColumn": model.time_column,
                "completenessLagDays": model.completeness_lag_days,
                "defaultFilters": {
                    name: list(values)
                    for name, values in model.default_filters
                },
                "partitionDimension": model.partition_dimension,
                "freshnessModel": model.freshness_model,
                "columns": [
                    {"name": column.name, "description": column.description}
                    for column in model.columns
                ],
                "dimensions": [
                    {"name": d.name, "description": d.description}
                    for d in model.dimensions
                ],
                "measures": [
                    {
                        "name": m.name,
                        "description": m.description,
                        "format": m.format,
                        "higherIs": m.higher_is,
                    }
                    for m in model.measures
                ],
            }
            for model in SEMANTIC_MODELS
        ],
    }


class SemanticQueryError(ValueError):
    """A request referenced names outside the registry or invalid bounds."""


_GRAINS = {"day": "day", "week": "week", "month": "month"}

MAX_MEASURES = 8
MAX_DIMENSIONS = 3
MAX_FILTER_VALUES = 50
MAX_LIMIT = 5000


@dataclass(frozen=True)
class SemanticQuery:
    model: str
    measures: tuple[str, ...]
    dimensions: tuple[str, ...] = ()
    filters: dict[str, tuple[str, ...]] = field(default_factory=dict)
    grain: str | None = None
    start: date | None = None
    end: date | None = None
    limit: int = 1000


def build_semantic_query(
    query: SemanticQuery,
) -> tuple[str, list[Any], list[dict[str, str]], dict[str, list[str]]]:
    """Compile a request to (sql, parameters, column descriptors).

    Every identifier in the emitted SQL comes from the registry; caller
    input only selects registry entries or travels as bind parameters.
    """
    model = find_model(query.model)
    if model is None:
        raise SemanticQueryError(f"Unknown semantic model: {query.model!r}")
    if not query.measures:
        raise SemanticQueryError("At least one measure is required.")
    if len(query.measures) > MAX_MEASURES:
        raise SemanticQueryError(f"At most {MAX_MEASURES} measures per query.")
    if len(query.dimensions) > MAX_DIMENSIONS:
        raise SemanticQueryError(
            f"At most {MAX_DIMENSIONS} dimensions per query."
        )
    if not 1 <= query.limit <= MAX_LIMIT:
        raise SemanticQueryError(f"limit must be between 1 and {MAX_LIMIT}.")
    partition = model.partition_dimension
    if partition and not (
        query.filters.get(partition) or partition in query.dimensions
    ):
        # Every row repeats once per partition member (one per virtual tag
        # dimension); an unscoped sum multiplies totals by their count.
        raise SemanticQueryError(
            f"Model {model.name!r} repeats every row once per {partition}; "
            f"filter or group by {partition!r}."
        )

    columns: list[dict[str, str]] = []
    select: list[str] = []
    group: list[str] = []
    parameters: list[Any] = []

    if query.grain is not None:
        if model.time_column is None:
            raise SemanticQueryError(
                f"Model {model.name!r} has no time column; omit grain."
            )
        if query.grain not in _GRAINS:
            raise SemanticQueryError(
                f"grain must be one of {sorted(_GRAINS)}."
            )
        select.append(
            f"date_trunc('{_GRAINS[query.grain]}', {model.time_column})"
            " AS period"
        )
        group.append("1")
        columns.append({"name": "period", "kind": "time", "format": "date"})

    for name in query.dimensions:
        dimension = model.dimension(name)
        if dimension is None:
            raise SemanticQueryError(
                f"Unknown dimension {name!r} on model {model.name!r}."
            )
        select.append(f"{dimension.column} AS {dimension.name}")
        group.append(str(len(select)))
        columns.append(
            {"name": dimension.name, "kind": "dimension", "format": "text"}
        )

    for name in query.measures:
        measure = model.measure(name)
        if measure is None:
            raise SemanticQueryError(
                f"Unknown measure {name!r} on model {model.name!r}."
            )
        select.append(f"{measure.expression} AS {measure.name}")
        columns.append(
            {"name": measure.name, "kind": "measure", "format": measure.format}
        )

    where: list[str] = []
    if query.start is not None or query.end is not None:
        if model.time_column is None:
            raise SemanticQueryError(
                f"Model {model.name!r} has no time column; omit start/end."
            )
        if query.start is not None:
            where.append(f"CAST({model.time_column} AS DATE) >= ?")
            parameters.append(query.start)
        if query.end is not None:
            where.append(f"CAST({model.time_column} AS DATE) <= ?")
            parameters.append(query.end)
    if (
        query.end is None
        and model.time_column is not None
        and model.completeness_lag_days > 0
    ):
        # The source is still filling its most recent days; excluding them
        # by default keeps partial data from charting as a collapse. An
        # explicit end date overrides deliberately.
        where.append(
            f"CAST({model.time_column} AS DATE) <= current_date"
            f" - INTERVAL {int(model.completeness_lag_days)} DAY"
        )
    for name, values in query.filters.items():
        dimension = model.dimension(name)
        if dimension is None:
            raise SemanticQueryError(
                f"Unknown filter dimension {name!r} on model {model.name!r}."
            )
        if not values:
            continue
        if len(values) > MAX_FILTER_VALUES:
            raise SemanticQueryError(
                f"At most {MAX_FILTER_VALUES} values per filter."
            )
        placeholders = ", ".join("?" for _ in values)
        where.append(f"{dimension.column} IN ({placeholders})")
        parameters.extend(values)

    applied_defaults: dict[str, list[str]] = {}
    for name, values in model.default_filters:
        # A caller who filters or groups by the dimension has addressed it
        # deliberately; only an untouched dimension gets the safe default.
        # An empty filter list filters nothing, so it does not count:
        # {"cost_type": []} used to drop the ActualCost default and sum
        # actual and amortized cost together.
        if query.filters.get(name) or name in query.dimensions:
            continue
        dimension = model.dimension(name)
        if dimension is None or not values:
            continue
        placeholders = ", ".join("?" for _ in values)
        where.append(f"{dimension.column} IN ({placeholders})")
        parameters.extend(values)
        applied_defaults[name] = list(values)

    sql = f"SELECT {', '.join(select)}\nFROM {model.view_name}"
    if where:
        sql += "\nWHERE " + " AND ".join(where)
    if group:
        sql += "\nGROUP BY " + ", ".join(group)
    order: list[str] = []
    if query.grain is not None:
        order.append("period ASC")
    if query.dimensions or query.grain is None:
        order.append(f"{query.measures[0]} DESC")
    sql += "\nORDER BY " + ", ".join(order)
    sql += f"\nLIMIT {int(query.limit)}"
    return sql, parameters, columns, applied_defaults
