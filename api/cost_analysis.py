"""Bounded cost chart series; all filters come from the report's parameterized scope."""
from typing import Any


def grouped_cost_daily(db: Any, group_by: str, where: str, params: list[Any]) -> list[dict[str, Any]]:
    dimensions = {
        "service": ("COALESCE(NULLIF(cost.service_name, ''), 'Unallocated')", "COALESCE(NULLIF(cost.service_name, ''), 'Unallocated')"),
        "subscription": ("cost.subscription_id", "COALESCE(names.name, cost.subscription_id)"),
        "resourceGroup": ("COALESCE(NULLIF(resource.resource_group, ''), 'Unallocated')", "COALESCE(NULLIF(resource.resource_group, ''), 'Unallocated')"),
        "region": ("COALESCE(NULLIF(resource.region, ''), 'Global/unmapped')", "COALESCE(NULLIF(resource.region, ''), 'Global/unmapped')"),
        "resource": ("COALESCE(NULLIF(cost.resource_id, ''), 'Unallocated')", "COALESCE(NULLIF(resource.name, ''), NULLIF(cost.resource_id, ''), 'Unallocated')"),
    }
    if group_by not in dimensions:
        raise ValueError("Unsupported cost grouping")
    key, label = dimensions[group_by]
    # Rank across the whole window, not each day. The tail remains in an
    # explicit bucket (including credits); its label cannot collide with a
    # real service called Other because the identity is separate.
    rows = db.execute(f"""
        WITH names AS (
            SELECT subscription_id, any_value(NULLIF(subscription_name, '')) AS name
            FROM resources_current GROUP BY subscription_id
        ), facts AS (
            SELECT cost.usage_date AS day, {key} AS id, {label} AS label, cost.amount
            FROM daily_cost_history cost
            LEFT JOIN resources_current resource ON lower(resource.resource_id) = cost.resource_id
            LEFT JOIN names ON names.subscription_id = cost.subscription_id
            WHERE {where}
        ), leaders AS (
            SELECT id FROM facts GROUP BY id ORDER BY abs(sum(amount)) DESC, id LIMIT 7
        )
        SELECT day, CASE WHEN leaders.id IS NULL THEN '__tail__' ELSE 'item:' || facts.id END AS series,
               CASE WHEN leaders.id IS NULL THEN 'Other' ELSE any_value(label) END AS name,
               sum(amount)
        FROM facts LEFT JOIN leaders ON leaders.id = facts.id
        GROUP BY day, series, leaders.id ORDER BY day, series
    """, params).fetchall()
    return [{"date": row[0].isoformat(), "id": row[1], "name": row[2], "amount": round(float(row[3] or 0), 6)} for row in rows]
