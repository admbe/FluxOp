"""Export one table or chart from an Ask Flux answer as CSV or XLSX.

The answer is already in the reader's browser; this turns one of its blocks
(a Markdown table, or a chart block's data rows) into the governed tabular
export that every other Flux download uses (``api.main._tabular_export``),
so formula escaping and the XLSX Metadata sheet apply here too. The
Metadata sheet records the request id, the question, the model that
answered, and the generation time.

Nothing here reads the analytical plane: the rows come from the request
body, bounded to ``ROW_LIMIT``. Readers may call it.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from pydantic import Field

from .models import ApiModel
from .semantic_console import export_table

ROW_LIMIT = 50_000
MARKDOWN_LIMIT = 4_000_000
_logger = logging.getLogger("flux.intelligence")

_ESCAPED_PIPE = "\x00PIPE\x00"
_SEPARATOR_CELL = re.compile(r"^:?-+:?$")
_NUMBER = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")

Cell = str | int | float | bool | None


class IntelligenceExportRequest(ApiModel):
    """One answer block for download.

    ``kind="table"`` parses the first Markdown table in ``markdown`` (the
    UI sends the table's own source slice; ``tableIndex`` selects another
    when a whole block is sent). ``kind="chart"`` exports ``data`` with
    ``xKey`` first and ``yKeys`` next.
    """

    format: Literal["csv", "xlsx"] = "csv"
    kind: Literal["table", "chart"]
    markdown: str = Field(default="", max_length=MARKDOWN_LIMIT)
    table_index: int = Field(default=0, ge=0, le=500)
    title: str = Field(default="", max_length=200)
    x_key: str = Field(default="", max_length=120)
    y_keys: list[str] = Field(default_factory=list, max_length=20)
    data: list[dict[str, Cell]] = Field(default_factory=list, max_length=ROW_LIMIT)
    request_id: str = Field(default="", max_length=80)
    question: str = Field(default="", max_length=12000)


def _split_row(line: str) -> list[str]:
    """Cells of one table line: outer pipes optional, ``\\|`` kept literal."""
    text = line.strip().replace("\\|", _ESCAPED_PIPE)
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip().replace(_ESCAPED_PIPE, "|") for cell in text.split("|")]


def _is_separator(line: str) -> bool:
    if "|" not in line and "-" not in line:
        return False
    cells = _split_row(line)
    stripped = [cell.replace(" ", "") for cell in cells]
    return bool(stripped) and all(_SEPARATOR_CELL.match(cell) for cell in stripped)


def _clean_cell(value: str) -> Cell:
    """Plain text for a Markdown cell; pure numbers become numbers.

    Emphasis and code wrappers are dropped (``**Total**`` -> ``Total``) so
    a spreadsheet does not show asterisks. Numbers with thousands
    separators become numeric cells; anything else (currency symbols,
    percent signs, units) stays text as written.
    """
    text = value.strip()
    for wrapper in ("**", "__", "`", "*", "_"):
        if len(text) > 2 * len(wrapper) and text.startswith(wrapper) and text.endswith(wrapper):
            text = text[len(wrapper):-len(wrapper)].strip()
    if _NUMBER.match(text):
        plain = text.replace(",", "")
        try:
            return int(plain) if "." not in plain else float(plain)
        except ValueError:
            return text
    return text


def parse_markdown_tables(text: str) -> list[tuple[list[str], list[list[Cell]]]]:
    """Every GFM table in ``text`` as (headers, rows).

    A table is a header line, a separator line of dashes (optional colons),
    and the data lines that follow until a blank line or a line with no
    pipe. Outer pipes are optional, ``\\|`` is a literal pipe, ragged rows
    are padded or truncated to the header width, and headers are
    de-duplicated the way the SQL export does.
    """
    lines = text.splitlines()
    tables: list[tuple[list[str], list[list[Cell]]]] = []
    index = 0
    while index < len(lines) - 1:
        header_line, separator_line = lines[index], lines[index + 1]
        if "|" in header_line and _is_separator(separator_line):
            headers = [
                str(_clean_cell(cell)) or f"column_{position + 1}"
                for position, cell in enumerate(_split_row(header_line))
            ]
            width = len(headers)
            rows: list[list[Cell]] = []
            index += 2
            while index < len(lines):
                line = lines[index]
                if not line.strip() or "|" not in line:
                    break
                cells = [_clean_cell(cell) for cell in _split_row(line)]
                cells = (cells + [""] * width)[:width]
                rows.append(cells)
                index += 1
            tables.append((headers, rows))
            continue
        index += 1
    return tables


def table_export(markdown: str, table_index: int = 0) -> tuple[list[str], list[dict[str, Any]]]:
    tables = parse_markdown_tables(markdown)
    if not tables:
        raise ValueError("No Markdown table was found in this block.")
    if table_index >= len(tables):
        raise ValueError(
            f"This block holds {len(tables)} table(s); tableIndex {table_index} is out of range."
        )
    headers, rows = tables[table_index]
    return export_table(headers, rows)


def chart_export(
    x_key: str,
    y_keys: list[str],
    data: list[dict[str, Cell]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Chart rows with the category first, the series next, extras last."""
    if not data:
        raise ValueError("This chart has no data rows to export.")
    columns: list[str] = []
    for key in [x_key, *y_keys]:
        if key and key not in columns:
            columns.append(key)
    for row in data:
        for key in row:
            if key not in columns:
                columns.append(key)
    columns = [column for column in columns if column][:80]
    if not columns:
        raise ValueError("This chart has no columns to export.")
    return export_table(columns, [[row.get(column, "") for column in columns] for row in data])


def _model_for_request(database: Any, request_id: str) -> str:
    """The model that answered ``request_id``, from usage metadata."""
    if not request_id:
        return ""
    try:
        with database.operational_connect(read_only=True) as db:
            row = db.execute(
                "SELECT model FROM intelligence_usage_events WHERE request_id = ?",
                [request_id],
            ).fetchone()
    except Exception as error:  # metadata only: never fail the download
        _logger.debug("intelligence export model lookup failed: %s", error)
        return ""
    return str(row[0] or "") if row else ""


def _slug(value: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:48]
    return slug or fallback


def build_answer_export(
    payload: IntelligenceExportRequest,
    database: Any,
) -> dict[str, Any]:
    """Fields, rows, filename and Metadata rows for ``_tabular_export``.

    Raises ValueError with a user-facing message when the block holds no
    exportable table or chart.
    """
    if payload.kind == "table":
        fields, rows = table_export(payload.markdown, payload.table_index)
    else:
        fields, rows = chart_export(payload.x_key, payload.y_keys, payload.data)
    truncated = len(rows) > ROW_LIMIT
    rows = rows[:ROW_LIMIT]
    title = payload.title.strip()
    metadata = {
        "requestId": payload.request_id,
        "question": payload.question.strip()[:2000],
        "model": _model_for_request(database, payload.request_id),
        "block": title or payload.kind,
        "blockKind": payload.kind,
        "rowCount": len(rows),
        "rowLimit": ROW_LIMIT,
        "truncated": truncated,
    }
    return {
        "fields": fields,
        "rows": rows,
        "metadata": metadata,
        "truncated": truncated,
        "filenameBase": "flux-answer-" + _slug(title, payload.kind),
    }
