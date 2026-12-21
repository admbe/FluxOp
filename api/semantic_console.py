"""SQL console support over the governed semantic views.

Everything the Explore SQL console and Ask Flux share beyond validation and
execution (which stay in :mod:`api.expert_explorer`):

- A curated examples gallery. The same examples are served to the console,
  quoted as worked examples in the NL-to-SQL prompt, and executed by the
  test suite, so a gallery query cannot quietly rot.
- A review of generated SQL for mis-steers the validator cannot see because
  the statement is perfectly legal: a Flux virtual tag read as an Azure
  resource type, spend answered from an inventory estimate, or a virtual tag
  view summed across dimensions.
- Column descriptions and sample values for the schema browser.
- Row shaping for downloads through the governed tabular export.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from .expert_explorer import run_expert_query
from .semantic_layer import SEMANTIC_MODELS, SemanticModel

EXPORT_ROW_LIMIT = 50_000
EXPORT_TIMEOUT_SECONDS = 60.0
SAMPLE_VALUE_LIMIT = 8
SAMPLE_TIMEOUT_SECONDS = 10.0
_SAMPLE_TEXT_LIMIT = 200

VIRTUAL_TAG_VIEWS = ("semantic_virtual_tag_spend", "semantic_virtual_tag_assignments")


# ---------------------------------------------------------------------------
# Examples gallery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConsoleExample:
    id: str
    title: str
    category: str
    description: str
    question: str
    sql: str
    # Also quoted as a worked example in the NL-to-SQL system prompt.
    worked: bool = False
    explanation: str = ""


_LAST_COMPLETE_MONTH = (
    "CAST(date_trunc('month', current_date - INTERVAL 1 MONTH) AS DATE)"
)

EXAMPLES: tuple[ConsoleExample, ...] = (
    ConsoleExample(
        id="daily-spend",
        title="Daily spend, last 30 days",
        category="Spend",
        description="Actual cost per day from the governed cost facts.",
        question="How is daily spend trending over the last 30 days?",
        sql=(
            "-- Daily actual spend, last 30 days\n"
            "SELECT usage_date, currency, SUM(amount) AS actual_cost\n"
            "FROM semantic_daily_cost\n"
            "WHERE cost_type = 'ActualCost'\n"
            "  AND usage_date >= current_date - INTERVAL 30 DAY\n"
            "GROUP BY usage_date, currency\n"
            "ORDER BY usage_date"
        ),
    ),
    ConsoleExample(
        id="top-services",
        title="Top services",
        category="Spend",
        description="The ten services with the most actual spend in 30 days.",
        question="Which services drove spend over the last 30 days?",
        sql=(
            "-- Top services by actual spend, last 30 days\n"
            "SELECT service_name, currency, SUM(amount) AS actual_cost\n"
            "FROM semantic_daily_cost\n"
            "WHERE cost_type = 'ActualCost'\n"
            "  AND usage_date >= current_date - INTERVAL 30 DAY\n"
            "GROUP BY service_name, currency\n"
            "ORDER BY actual_cost DESC\n"
            "LIMIT 10"
        ),
        worked=True,
        explanation=(
            "Spend comes from semantic_daily_cost with one cost type, grouped "
            "by currency so amounts in different currencies never add up."
        ),
    ),
    ConsoleExample(
        id="service-trend",
        title="Service trend, stacked",
        category="Spend",
        description="Daily actual spend by service in the main currency.",
        question="How is each service's daily spend moving this month?",
        sql=(
            "-- Daily actual spend by service, last 30 days (main currency)\n"
            "WITH main_currency AS (\n"
            "  SELECT currency\n"
            "  FROM semantic_daily_cost\n"
            "  WHERE cost_type = 'ActualCost'\n"
            "  GROUP BY currency\n"
            "  ORDER BY SUM(abs(amount)) DESC\n"
            "  LIMIT 1\n"
            ")\n"
            "SELECT usage_date, service_name, SUM(amount) AS actual_cost\n"
            "FROM semantic_daily_cost\n"
            "WHERE cost_type = 'ActualCost'\n"
            "  AND usage_date >= current_date - INTERVAL 30 DAY\n"
            "  AND currency IN (SELECT currency FROM main_currency)\n"
            "GROUP BY usage_date, service_name\n"
            "ORDER BY usage_date"
        ),
    ),
    ConsoleExample(
        id="month-over-month",
        title="Month over month",
        category="Spend",
        description="Monthly actual spend with the change from the prior month.",
        question="How did monthly spend change month over month?",
        sql=(
            "-- Monthly actual spend and change versus the prior month\n"
            "WITH monthly AS (\n"
            "  SELECT CAST(date_trunc('month', usage_date) AS DATE) AS month,\n"
            "         currency, SUM(amount) AS actual_cost\n"
            "  FROM semantic_daily_cost\n"
            "  WHERE cost_type = 'ActualCost'\n"
            "  GROUP BY 1, 2\n"
            ")\n"
            "SELECT month, currency, actual_cost,\n"
            "       actual_cost - lag(actual_cost) OVER (\n"
            "         PARTITION BY currency ORDER BY month\n"
            "       ) AS change_from_prior_month\n"
            "FROM monthly\n"
            "ORDER BY month"
        ),
    ),
    ConsoleExample(
        id="virtual-tag-highest-spend",
        title="Highest spend by virtual tag",
        category="Virtual tags",
        description=(
            "Last complete month's spend by Flux virtual tag value, across "
            "every dimension, Unclassified left out."
        ),
        question="Report on the highest spend by Flux virtual tag",
        sql=(
            "-- Highest spend by Flux virtual tag value, last complete month\n"
            "SELECT tag_value,\n"
            "       dimension_name,\n"
            "       currency,\n"
            "       SUM(amortized_cost) AS amortized_cost,\n"
            "       SUM(actual_cost) AS actual_cost,\n"
            "       COUNT(DISTINCT NULLIF(lower(resource_id), '')) AS resources\n"
            "FROM semantic_virtual_tag_spend\n"
            f"WHERE usage_month = {_LAST_COMPLETE_MONTH}\n"
            "  AND assignment_method <> 'unclassified'\n"
            "GROUP BY dimension_key, dimension_name, tag_value, currency\n"
            "ORDER BY amortized_cost DESC\n"
            "LIMIT 25"
        ),
        worked=True,
        explanation=(
            "A virtual tag is a Flux dimension, not a resource type. "
            "semantic_virtual_tag_spend carries the governed cost facts with "
            "actual and amortized cost in separate columns; grouping by "
            "dimension_key keeps each cost line counted once per dimension, "
            "currency is never mixed, and Unclassified is excluded from the "
            "ranking."
        ),
    ),
    ConsoleExample(
        id="virtual-tag-trend",
        title="Virtual tag trend",
        category="Virtual tags",
        description=(
            "Six months of amortized spend by value for the dimension that "
            "classifies the most spend."
        ),
        question="How has spend by virtual tag value moved over six months?",
        sql=(
            "-- Monthly amortized spend by value, busiest virtual tag dimension\n"
            "WITH top_dimension AS (\n"
            "  SELECT dimension_key\n"
            "  FROM semantic_virtual_tag_spend\n"
            "  WHERE assignment_method <> 'unclassified'\n"
            "    AND usage_date >= current_date - INTERVAL 6 MONTH\n"
            "  GROUP BY dimension_key\n"
            "  ORDER BY SUM(abs(amortized_cost)) DESC\n"
            "  LIMIT 1\n"
            "),\n"
            "main_currency AS (\n"
            "  SELECT currency\n"
            "  FROM semantic_daily_cost\n"
            "  GROUP BY currency\n"
            "  ORDER BY SUM(abs(amount)) DESC\n"
            "  LIMIT 1\n"
            ")\n"
            "SELECT usage_month, tag_value, SUM(amortized_cost) AS amortized_cost\n"
            "FROM semantic_virtual_tag_spend\n"
            "WHERE dimension_key IN (SELECT dimension_key FROM top_dimension)\n"
            "  AND currency IN (SELECT currency FROM main_currency)\n"
            "  AND usage_date >= current_date - INTERVAL 6 MONTH\n"
            "GROUP BY usage_month, tag_value\n"
            "ORDER BY usage_month"
        ),
    ),
    ConsoleExample(
        id="virtual-tag-coverage",
        title="Virtual tag coverage",
        category="Virtual tags",
        description=(
            "How much of last month's amortized spend each dimension "
            "classifies."
        ),
        question="How much of our spend do virtual tags classify?",
        sql=(
            "-- Classified share of last month's amortized spend per dimension\n"
            "SELECT dimension_name,\n"
            "       currency,\n"
            "       SUM(CASE WHEN assignment_method <> 'unclassified'\n"
            "                THEN amortized_cost ELSE 0 END) AS classified_cost,\n"
            "       SUM(CASE WHEN assignment_method = 'unclassified'\n"
            "                THEN amortized_cost ELSE 0 END) AS unclassified_cost,\n"
            "       ROUND(100.0 * SUM(CASE WHEN assignment_method <> 'unclassified'\n"
            "                              THEN amortized_cost ELSE 0 END)\n"
            "             / NULLIF(SUM(amortized_cost), 0), 1) AS classified_percent\n"
            "FROM semantic_virtual_tag_spend\n"
            f"WHERE usage_month = {_LAST_COMPLETE_MONTH}\n"
            "GROUP BY dimension_key, dimension_name, currency\n"
            "ORDER BY classified_percent DESC"
        ),
    ),
    ConsoleExample(
        id="virtual-tag-assignment-methods",
        title="How virtual tags are assigned",
        category="Virtual tags",
        description=(
            "Resources per dimension by assignment method: rule, override, "
            "native tag, or unclassified."
        ),
        question="How were our virtual tag values assigned?",
        sql=(
            "-- Resources per virtual tag dimension by how the value was assigned\n"
            "SELECT dimension_name,\n"
            "       assignment_method,\n"
            "       COUNT(DISTINCT lower(resource_id)) AS resources\n"
            "FROM semantic_virtual_tag_assignments\n"
            "GROUP BY dimension_key, dimension_name, assignment_method\n"
            "ORDER BY dimension_name, resources DESC"
        ),
        worked=True,
        explanation=(
            "semantic_virtual_tag_assignments has one row per resource per "
            "dimension with assignment_method, so grouping by dimension_key "
            "counts each resource once per dimension."
        ),
    ),
    ConsoleExample(
        id="billed-vs-effective",
        title="Billed against effective",
        category="FOCUS",
        description="Daily invoice-basis against amortized FOCUS cost.",
        question="How does billed cost compare with effective cost?",
        sql=(
            "-- Daily billed and effective FOCUS cost (main billing currency)\n"
            "WITH main_currency AS (\n"
            "  SELECT billing_currency\n"
            "  FROM semantic_focus_cost\n"
            "  GROUP BY billing_currency\n"
            "  ORDER BY SUM(abs(billed_cost)) DESC\n"
            "  LIMIT 1\n"
            ")\n"
            "SELECT CAST(charge_period_start AS DATE) AS day,\n"
            "       SUM(billed_cost) AS billed,\n"
            "       SUM(effective_cost) AS effective\n"
            "FROM semantic_focus_cost\n"
            "WHERE billing_currency IN (SELECT billing_currency FROM main_currency)\n"
            "GROUP BY 1\n"
            "ORDER BY 1"
        ),
    ),
    ConsoleExample(
        id="estate-mix",
        title="Estate mix",
        category="Estate",
        description="Resource counts by Azure resource type.",
        question="Which resource types dominate the estate?",
        sql=(
            "-- Current resources by Azure resource type\n"
            "SELECT resource_type, COUNT(*) AS resources\n"
            "FROM semantic_inventory\n"
            "GROUP BY 1\n"
            "ORDER BY 2 DESC\n"
            "LIMIT 12"
        ),
    ),
)


def console_examples() -> list[dict[str, Any]]:
    return [
        {
            "id": example.id,
            "title": example.title,
            "category": example.category,
            "description": example.description,
            "question": example.question,
            "sql": example.sql,
            "worked": example.worked,
        }
        for example in EXAMPLES
    ]


def _active_dimensions(database: Any) -> list[tuple[str, str]]:
    try:
        dimensions = database.virtual_tag_dimensions(include_inactive=False)
    except Exception:  # noqa: BLE001 - guidance is best-effort
        return []
    cleaned: list[tuple[str, str]] = []
    for item in dimensions:
        key = re.sub(r"\s+", " ", str(item.get("key") or "")).strip()[:80]
        name = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()[:80]
        if key:
            cleaned.append((key, name))
    return cleaned


def expert_prompt_guidance(database: Any) -> str:
    """Virtual tag dimension list and worked examples for the SQL prompt."""
    lines = ["", "Flux virtual tag dimensions:"]
    dimensions = _active_dimensions(database)
    if dimensions:
        listed = "; ".join(
            f"{key} ({name})" if name and name != key else key
            for key, name in dimensions[:40]
        )
        lines.append(
            f"Active dimension_key values: {listed}. When a question names "
            "one of these (for example 'by department'), filter "
            "dimension_key to it."
        )
    else:
        lines.append(
            "The active dimension list is unavailable; group by "
            "dimension_key and dimension_name."
        )
    lines.append("")
    lines.append("Worked examples:")
    for example in EXAMPLES:
        if not example.worked:
            continue
        lines.append(f"Question: {example.question}")
        lines.append(f"SQL:\n{example.sql}")
        if example.explanation:
            lines.append(f"Why: {example.explanation}")
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Review: legal SQL that answers the wrong question
# ---------------------------------------------------------------------------

_VIRTUAL_TAG_QUESTION = re.compile(
    r"(?i)\bvirtual[\s_-]*tag|\bv[\s_-]?tags?\b|\bflux[\s_-]+tags?\b"
)
_SPEND_QUESTION = re.compile(
    r"(?i)\b(spend|spent|spending|cost|costs|costly|expensive|expenses?|"
    r"bill|billed|billing|charges?|dollars?|money)\b"
)
_ESTIMATE_QUESTION = re.compile(r"(?i)\bestimat")
_RESOURCE_TYPE = r"(?:\w+\s*\.\s*)?\"?resource_type\"?"
_RESOURCE_TYPE_EXPR = (
    rf"(?:(?:lower|upper|lcase|ucase|trim)\s*\(\s*{_RESOURCE_TYPE}\s*\)"
    rf"|{_RESOURCE_TYPE})"
)
_LITERAL = r"'((?:[^']|'')*)'"
_RESOURCE_TYPE_COMPARISON = re.compile(
    rf"(?is){_RESOURCE_TYPE_EXPR}\s*(?:not\s+)?"
    rf"(?:i?like|=|==|<>|!=|similar\s+to|!?~~\*?|glob)\s*{_LITERAL}"
)
_RESOURCE_TYPE_FUNCTION = re.compile(
    rf"(?is)\b(?:contains|starts_with|ends_with|prefix|suffix|"
    rf"regexp_matches|regexp_full_match|instr|strpos)\s*\(\s*"
    rf"{_RESOURCE_TYPE_EXPR}\s*,\s*{_LITERAL}"
)
_RESOURCE_TYPE_IN = re.compile(
    rf"(?is){_RESOURCE_TYPE_EXPR}\s+(?:not\s+)?in\s*\(([^)]*)\)"
)
# Real Azure types that legitimately contain "virtual".
_AZURE_VIRTUAL_TYPE = re.compile(
    r"(?i)virtual(?:machine|network|hub|wan|router|appliance|desktop|"
    r"cluster|instance|privatecloud)"
)
_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


def _without_comments(sql: str) -> str:
    return _COMMENTS.sub(" ", sql or "")


def _filters_resource_type_on_virtual(sql: str) -> bool:
    literals: list[str] = []
    literals.extend(m.group(1) for m in _RESOURCE_TYPE_COMPARISON.finditer(sql))
    literals.extend(m.group(1) for m in _RESOURCE_TYPE_FUNCTION.finditer(sql))
    for match in _RESOURCE_TYPE_IN.finditer(sql):
        literals.extend(re.findall(_LITERAL, match.group(1)))
    return any(
        "virtual" in literal.lower() and not _AZURE_VIRTUAL_TYPE.search(literal)
        for literal in literals
    )


def _references(sql: str, name: str) -> bool:
    return re.search(rf"(?i)\b{re.escape(name)}\b", sql) is not None


def review_expert_sql(question: str, sql: str) -> list[dict[str, str]]:
    """Warnings for valid SQL that mis-reads the question or the layer.

    ``question`` may be empty (handwritten console SQL); question-dependent
    checks are then skipped.
    """
    text = _without_comments(sql)
    warnings: list[dict[str, str]] = []
    names_virtual_tag = bool(question) and bool(
        _VIRTUAL_TAG_QUESTION.search(question)
    )
    reads_virtual_tag_view = any(_references(text, view) for view in VIRTUAL_TAG_VIEWS)

    if names_virtual_tag and _filters_resource_type_on_virtual(text):
        warnings.append({
            "code": "virtual_tag_resource_type",
            "message": (
                "The question names a Flux virtual tag, but the query filters "
                "resource_type on 'virtual'. Virtual tags are Flux showback "
                "dimensions in semantic_virtual_tag_spend and "
                "semantic_virtual_tag_assignments, not Azure resource types."
            ),
        })
    if names_virtual_tag and not reads_virtual_tag_view:
        warnings.append({
            "code": "virtual_tag_view_missing",
            "message": (
                "The question names a Flux virtual tag, but the query reads "
                "neither semantic_virtual_tag_spend nor "
                "semantic_virtual_tag_assignments, so it is not grouped by a "
                "virtual tag."
            ),
        })
    if (
        question
        and _SPEND_QUESTION.search(question)
        and not _ESTIMATE_QUESTION.search(question)
        and (
            _references(text, "estimated_m2d_cost")
            # The pre-2026-09 column name, still what older prompts produce.
            or _references(text, "estimated_monthly_cost")
        )
    ):
        warnings.append({
            "code": "inventory_estimate_for_spend",
            "message": (
                "Spend should come from the governed cost facts "
                "(semantic_daily_cost, semantic_focus_cost, or "
                "semantic_virtual_tag_spend). "
                "semantic_inventory.estimated_m2d_cost is a directional "
                "month-to-date estimate, not a monthly cost."
            ),
        })
    if reads_virtual_tag_view and not (
        _references(text, "dimension_key") or _references(text, "dimension_name")
    ):
        warnings.append({
            "code": "virtual_tag_dimension_unscoped",
            "message": (
                "The virtual tag views repeat every row once per virtual tag "
                "dimension. Filter or group by dimension_key, or totals are "
                "multiplied by the number of dimensions."
            ),
        })
    return warnings


def correction_prompt(warnings: list[dict[str, str]]) -> str:
    """Feedback for one regeneration round after a review finding."""
    return (
        "The SQL is valid but answers the wrong question. "
        + " ".join(item["message"] for item in warnings)
        + " Follow the rules and worked examples in the system prompt."
    )


# ---------------------------------------------------------------------------
# Schema browser
# ---------------------------------------------------------------------------

_RANGE_TYPES = re.compile(
    r"^(TINYINT|SMALLINT|INTEGER|INT|BIGINT|HUGEINT|UTINYINT|USMALLINT|"
    r"UINTEGER|UBIGINT|UHUGEINT|FLOAT|DOUBLE|REAL|DECIMAL|NUMERIC|DATE|"
    r"TIME|TIMESTAMP|INTERVAL)",
    re.IGNORECASE,
)


def _model_for_view(view: str) -> SemanticModel:
    wanted = str(view or "").strip().lower()
    for model in SEMANTIC_MODELS:
        if model.view_name == wanted or model.name == wanted:
            return model
    raise LookupError(f"{view!r} is not a governed semantic view.")


def _view_columns(database: Any, model: SemanticModel) -> list[tuple[str, str]]:
    with database.connect(read_only=True) as db:
        rows = db.execute(
            "SELECT column_name, data_type FROM information_schema.columns"
            " WHERE table_name = ? ORDER BY ordinal_position",
            [model.view_name],
        ).fetchall()
    return [(str(name), str(data_type)) for name, data_type in rows]


def describe_view_columns(database: Any, view: str) -> dict[str, Any]:
    """The served view's real columns and types with registry descriptions."""
    model = _model_for_view(view)
    columns = _view_columns(database, model)
    described = {column.name: column.description for column in model.columns}
    dimensions = {dimension.column: dimension for dimension in model.dimensions}
    return {
        "view": model.view_name,
        "model": model.name,
        "available": bool(columns),
        "partitionDimension": model.partition_dimension,
        "columns": [
            {
                "name": name,
                "type": data_type,
                "description": described.get(name)
                or (dimensions[name].description if name in dimensions else ""),
                "role": (
                    "time"
                    if name == model.time_column
                    else "dimension" if name in dimensions else "column"
                ),
            }
            for name, data_type in columns
        ],
    }


def _json_cell(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value[:_SAMPLE_TEXT_LIMIT]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:_SAMPLE_TEXT_LIMIT]


def sample_column_values(database: Any, view: str, column: str) -> dict[str, Any]:
    """Top values (text-like columns) or the range (numbers and dates).

    The view comes from the registry and the column must be one the served
    view really has; only then is it quoted into SQL. Execution reuses the
    console's read-only, watchdog-guarded runner.
    """
    model = _model_for_view(view)
    types = dict(_view_columns(database, model))
    if column not in types:
        raise LookupError(f"{column!r} is not a column of {model.view_name}.")
    identifier = '"' + column.replace('"', '""') + '"'
    data_type = types[column]
    if _RANGE_TYPES.match(data_type):
        sql = (
            f"SELECT min({identifier}) AS minimum, max({identifier}) AS maximum,"
            f" count({identifier}) AS non_null, count(*) AS total"
            f" FROM {model.view_name}"
        )
        result = run_expert_query(
            database, sql, row_limit=1, timeout_seconds=SAMPLE_TIMEOUT_SECONDS
        )
        row = result["rows"][0] if result["rows"] else [None, None, 0, 0]
        return {
            "view": model.view_name,
            "column": column,
            "type": data_type,
            "kind": "range",
            "values": [],
            "range": {
                "minimum": _json_cell(row[0]),
                "maximum": _json_cell(row[1]),
                "nonNull": int(row[2] or 0),
                "total": int(row[3] or 0),
            },
            "durationMs": result["durationMs"],
        }
    sql = (
        f"SELECT CAST({identifier} AS VARCHAR) AS value, count(*) AS row_count"
        f" FROM {model.view_name} GROUP BY 1 ORDER BY 2 DESC, 1"
        f" LIMIT {SAMPLE_VALUE_LIMIT}"
    )
    result = run_expert_query(
        database,
        sql,
        row_limit=SAMPLE_VALUE_LIMIT,
        timeout_seconds=SAMPLE_TIMEOUT_SECONDS,
    )
    return {
        "view": model.view_name,
        "column": column,
        "type": data_type,
        "kind": "top",
        "values": [
            {"value": _json_cell(row[0]), "rows": int(row[1] or 0)}
            for row in result["rows"]
        ],
        "range": None,
        "durationMs": result["durationMs"],
    }


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _export_cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        # ISO text, as the JSON API returns: openpyxl cannot write
        # timezone-aware datetimes, and one representation keeps CSV and
        # XLSX identical.
        return value.isoformat()
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, default=str, separators=(",", ":"))
    return str(value)


def export_table(
    columns: list[str], rows: list[Any]
) -> tuple[list[str], list[dict[str, Any]]]:
    """Unique field names and dict rows for ``_tabular_export``.

    SQL may legally return two columns with one name; the export keys rows by
    name, so repeats get a numeric suffix instead of overwriting each other.
    """
    fields: list[str] = []
    taken: set[str] = set()
    for index, name in enumerate(columns):
        base = str(name or f"column_{index + 1}")
        candidate = base
        suffix = 2
        while candidate in taken:
            candidate = f"{base}_{suffix}"
            suffix += 1
        taken.add(candidate)
        fields.append(candidate)
    records = [
        {field: _export_cell(value) for field, value in zip(fields, row)}
        for row in rows
    ]
    return fields, records
