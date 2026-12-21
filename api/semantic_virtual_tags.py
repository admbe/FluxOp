"""Flux virtual tags, materialized for the semantic layer.

Virtual tag rules and overrides are operational state (PostgreSQL in
production) while the semantic views live in the DuckDB analytics plane.
The views cannot read across that boundary, so this module evaluates the
assignments once and writes three small tables beside the views:

- ``virtual_tag_dimensions_current``: the active dimensions, one row each.
- ``virtual_tag_resource_assignments_current``: the value every current
  resource carries per dimension.
- ``virtual_tag_cost_assignments_current``: the value every cost line key
  (resource and service) carries per dimension.

Evaluation is the virtual tag report's own: the same dimension list, active
rules, and override rows go through :func:`api.virtual_tags.effective_tags`
with the resource fields the report builds, and a dimension resolves exactly
the way ``VirtualTagsMixin.virtual_tag_report`` selects it. Nothing here
interprets a rule condition. Only matches are stored; the views turn a
missing row into ``Unclassified`` so spend always reconciles to the cost
facts.

The tables are rebuilt by ``refresh_current_views`` (direct-mode databases)
and on every snapshot candidate at publication, so a snapshot carries the
assignments as of the moment it was built. Both entry points fail soft: an
unreachable operational store leaves the previous tables in place rather
than blocking a refresh or a publication.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .virtual_tags import effective_tags

_logger = logging.getLogger("flux.semantic_virtual_tags")

DIMENSIONS_TABLE = "virtual_tag_dimensions_current"
RESOURCE_ASSIGNMENTS_TABLE = "virtual_tag_resource_assignments_current"
COST_ASSIGNMENTS_TABLE = "virtual_tag_cost_assignments_current"

# Rule condition fields a cost line supplies rather than the resource. When
# no active rule reads one, a resource's assignment is the same for every
# service it is billed under and evaluation can be shared.
_COST_LINE_FIELDS = ('"serviceName"', '"meterCategory"', '"billingScope"')

_INSERT_CHUNK = 500

# The report's resource read, deduplicated on the lower-cased id so a
# duplicate inventory row cannot double a resource's cost.
_RESOURCE_SQL = """
SELECT lower(resource_id) AS resource_key, name, subscription_id,
       subscription_name, resource_group, resource_type, region, tags_json
FROM resources_current
QUALIFY row_number() OVER (
    PARTITION BY lower(resource_id) ORDER BY resource_id
) = 1
"""

# Every cost line key the report can meet. NULL keys fold to '' the way the
# report's ``resource_id or ""`` does.
_COST_KEYS_SQL = """
SELECT COALESCE(lower(resource_id), '') AS resource_key,
       COALESCE(service_name, '') AS service_name
FROM daily_cost_history
WHERE cost_type IN ('ActualCost', 'AmortizedCost')
GROUP BY 1, 2
"""


@dataclass(frozen=True)
class VirtualTagInputs:
    """Operational virtual tag state read once for one materialization."""

    dimensions: tuple[dict[str, Any], ...]
    rules: tuple[dict[str, Any], ...]
    # Keyed by the stored resource_id, exactly as the report groups them.
    overrides: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    evaluated_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


def load_virtual_tag_inputs(database: Any) -> VirtualTagInputs | None:
    """Read dimensions, active rules, and overrides from the operational store.

    Call before opening a read-write handle on the analytics file: in
    development the operational store shares that file, and DuckDB refuses a
    read-only open beside a live read-write one. Returns None, logged, when
    the store cannot be read.
    """
    try:
        dimensions = database.virtual_tag_dimensions(include_inactive=False)
        rules = database.virtual_tag_rules(include_inactive=False)
        with database.operational_connect(read_only=True) as db:
            # Oldest first, as virtual_tag_overrides_for reads them: when
            # differently-cased copies of one override share a source, the
            # most recent is applied last and wins.
            rows = db.execute(
                "SELECT resource_id, tag_key, tag_value, source"
                " FROM virtual_tag_overrides ORDER BY updated_at"
            ).fetchall()
    except Exception as error:  # noqa: BLE001 - never block refresh/publish
        _logger.warning(
            "Virtual tag assignments not refreshed; the operational store "
            "could not be read: %s",
            error,
        )
        return None
    overrides: dict[str, list[dict[str, Any]]] = {}
    for resource_id, tag_key, tag_value, source in rows:
        # Azure resource IDs are case-insensitive and the report matches
        # overrides ignoring case, including rows a direct database import
        # stored mixed-case. Key them the same way.
        overrides.setdefault(str(resource_id or "").lower(), []).append(
            {"tagKey": tag_key, "tagValue": tag_value, "source": source}
        )
    return VirtualTagInputs(
        dimensions=tuple(dimensions),
        rules=tuple(rules),
        overrides=overrides,
    )


def dimension_match(
    resolved: dict[str, dict[str, str]], dimension_key: str
) -> dict[str, str] | None:
    """The report's selection: the first resolved key equal ignoring case."""
    wanted = dimension_key.lower()
    return next(
        (item for key, item in resolved.items() if key.lower() == wanted),
        None,
    )


def _reads_cost_line_fields(rules: tuple[dict[str, Any], ...]) -> bool:
    for rule in rules:
        text = json.dumps(rule.get("conditions") or {})
        if any(name in text for name in _COST_LINE_FIELDS):
            return True
    return False


def _tags(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _report_resource(resource_key: str, row: Any | None) -> dict[str, Any]:
    """The resource dict virtual_tag_report builds for one cost row."""
    if row is None:
        return {
            "resourceId": resource_key, "name": "", "subscriptionId": "",
            "subscriptionName": "", "resourceGroup": "", "resourceType": "",
            "region": "", "tags": {},
        }
    return {
        "resourceId": resource_key,
        "name": row[1] or "",
        "subscriptionId": row[2] or "",
        "subscriptionName": row[3] or "",
        "resourceGroup": row[4] or "",
        "resourceType": row[5] or "",
        "region": row[6] or "",
        "tags": _tags(row[7]),
    }


def _insert(connection: Any, table: str, width: int, rows: list[tuple]) -> None:
    placeholder = "(" + ", ".join("?" for _ in range(width)) + ")"
    for start in range(0, len(rows), _INSERT_CHUNK):
        batch = rows[start:start + _INSERT_CHUNK]
        connection.execute(
            f"INSERT INTO {table} VALUES " + ", ".join(placeholder for _ in batch),
            [value for row in batch for value in row],
        )


_TABLE_COLUMNS = {
    DIMENSIONS_TABLE: (
        " dimension_key VARCHAR, dimension_name VARCHAR,"
        " dimension_description VARCHAR, implicit BOOLEAN,"
        " evaluated_at TIMESTAMPTZ"
    ),
    RESOURCE_ASSIGNMENTS_TABLE: (
        " resource_key VARCHAR, dimension_key VARCHAR, tag_value VARCHAR,"
        " assignment_source VARCHAR, rule_id VARCHAR, rule_name VARCHAR"
    ),
    COST_ASSIGNMENTS_TABLE: (
        " resource_key VARCHAR, service_name VARCHAR,"
        " dimension_key VARCHAR, tag_value VARCHAR,"
        " assignment_source VARCHAR, rule_id VARCHAR, rule_name VARCHAR"
    ),
}


def ensure_virtual_tag_tables(connection: Any) -> None:
    """Create the three tables empty when they do not exist yet.

    Schema initialization calls this so the virtual tag semantic views can
    bind on a database that has never evaluated assignments; the views read
    a missing row as ``Unclassified``, so empty tables are honest. Existing
    tables (and their rows) are left untouched.
    """
    for table, columns in _TABLE_COLUMNS.items():
        connection.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns})")


def write_virtual_tag_tables(
    connection: Any, inputs: VirtualTagInputs | None
) -> dict[str, int] | None:
    """Evaluate assignments and (re)write the three tables on ``connection``.

    ``connection`` is a read-write DuckDB handle on the analytics file or on
    a private snapshot candidate. Returns row counts, or None when nothing
    was written (no inputs, sources missing, or a failure that was rolled
    back and logged).
    """
    if inputs is None:
        return None
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT table_name FROM information_schema.tables"
            ).fetchall()
        }
        if not {"resources_current", "daily_cost_history"} <= tables:
            return None
        resources = connection.execute(_RESOURCE_SQL).fetchall()
        cost_keys = connection.execute(_COST_KEYS_SQL).fetchall()
    except Exception as error:  # noqa: BLE001
        _logger.warning("Virtual tag assignments not refreshed: %s", error)
        return None

    dimensions = [
        (
            str(item["key"]),
            str(item.get("name") or item["key"]),
            str(item.get("description") or ""),
            bool(item.get("implicit")),
        )
        for item in inputs.dimensions
        if str(item.get("key") or "").strip()
    ]
    rules = list(inputs.rules)
    on = inputs.evaluated_at.date()
    by_key = {str(row[0]): row for row in resources}

    def matches(resource: dict[str, Any], resource_key: str) -> list[tuple]:
        resolved = effective_tags(
            resource, rules, inputs.overrides.get(resource_key, []), on
        )
        found = []
        for key, *_ in dimensions:
            match = dimension_match(resolved, key)
            if match is not None:
                found.append((
                    key,
                    str(match.get("value")),
                    str(match.get("source") or ""),
                    match.get("ruleId") or None,
                    match.get("ruleName") or None,
                ))
        return found

    resource_rows: list[tuple] = []
    for resource_key, row in by_key.items():
        resource = {**_report_resource(resource_key, row), "serviceName": ""}
        for found in matches(resource, resource_key):
            resource_rows.append((resource_key, *found))

    service_sensitive = _reads_cost_line_fields(inputs.rules)
    cache: dict[tuple[str, str], list[tuple]] = {}
    cost_rows: list[tuple] = []
    for resource_key, service_name in cost_keys:
        resource_key = str(resource_key)
        service_name = str(service_name)
        cache_key = (resource_key, service_name if service_sensitive else "")
        found_rows = cache.get(cache_key)
        if found_rows is None:
            resource = {
                **_report_resource(resource_key, by_key.get(resource_key)),
                "serviceName": service_name,
            }
            found_rows = matches(resource, resource_key)
            cache[cache_key] = found_rows
        for found in found_rows:
            cost_rows.append((resource_key, service_name, *found))

    try:
        connection.execute("BEGIN TRANSACTION")
        for table, columns in _TABLE_COLUMNS.items():
            connection.execute(f"CREATE OR REPLACE TABLE {table} ({columns})")
        _insert(
            connection, DIMENSIONS_TABLE, 5,
            [(*item, inputs.evaluated_at) for item in dimensions],
        )
        _insert(connection, RESOURCE_ASSIGNMENTS_TABLE, 6, resource_rows)
        _insert(connection, COST_ASSIGNMENTS_TABLE, 7, cost_rows)
        connection.execute("COMMIT")
    except Exception as error:  # noqa: BLE001
        try:
            connection.execute("ROLLBACK")
        except Exception:  # noqa: BLE001 - rollback must not mask the cause
            pass
        _logger.warning("Virtual tag assignments not written: %s", error)
        return None
    return {
        "dimensions": len(dimensions),
        "resourceAssignments": len(resource_rows),
        "costAssignments": len(cost_rows),
    }
