"""Virtual-tag configuration transfer: export, import validation and planning.

Everything here is pure (no database). ``VirtualTagConfigMixin`` loads the
current operational state, asks this module for a plan, and writes the plan
in one transaction with a change-set record.

Formats
-------
- JSON is the lossless document: ``format`` + ``schemaVersion`` and the
  ``dimensions``, ``rules`` and ``overrides`` sections. Rule ``priority`` is
  the evaluation order (lowest number wins); dimension ``position`` is the
  display order (0 = unordered, sorted by name after ordered dimensions).
- CSV holds one section per file, for bulk editing.
- XLSX holds one sheet per section (Dimensions, Rules, Overrides).

Tabular formats carry rule ``conditions`` as JSON text so nested groups
survive a spreadsheet round trip; ``conditionsSummary``, ``version``,
``updatedBy`` and ``updatedAt`` are informational and ignored on import.

Import modes
------------
- ``merge`` adds and updates the items in the file and removes nothing.
- ``replace`` also removes items missing from a section the file contains:
  rules and dimensions become ``inactive`` (the reversible soft delete the
  editor uses), overrides are deleted. Sections absent from the file are
  never touched.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import date, datetime
from typing import Any

from .virtual_tags import effective_tags, rule_active, rule_matches, validate_rule

CONFIG_FORMAT = "flux.virtual-tags.config"
SCHEMA_VERSION = 1
SECTIONS: tuple[str, ...] = ("dimensions", "rules", "overrides")
IMPORT_MODES = ("merge", "replace")
UPLOAD_FORMATS = ("json", "csv", "xlsx")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_ITEMS_PER_SECTION = 100_000
MAX_PROBLEMS = 500
DIFF_ENTRY_LIMIT = 200
IMPACT_SAMPLE_LIMIT = 50
RULE_MATCH_COUNT_LIMIT = 300

DIMENSION_FIELDS: tuple[str, ...] = ("key", "name", "description", "status", "position", "allowedValues")
RULE_FIELDS: tuple[str, ...] = (
    "ruleId", "name", "tagKey", "tagValue", "effect", "priority", "status",
    "effectiveFrom", "effectiveTo", "conditions",
)
OVERRIDE_FIELDS: tuple[str, ...] = ("resourceId", "tagKey", "tagValue", "source", "note")
SECTION_FIELDS = {
    "dimensions": DIMENSION_FIELDS,
    "rules": RULE_FIELDS,
    "overrides": OVERRIDE_FIELDS,
}
ENTITY_SECTIONS = {"dimension": "dimensions", "rule": "rules", "override": "overrides"}
SECTION_ENTITIES = {section: entity for entity, section in ENTITY_SECTIONS.items()}

TABLE_COLUMNS = {
    "dimensions": ["key", "name", "description", "status", "position", "allowedValues", "version", "updatedBy", "updatedAt"],
    "rules": [
        "ruleId", "tagKey", "name", "effect", "tagValue", "priority", "status",
        "effectiveFrom", "effectiveTo", "conditions", "conditionsSummary",
        "version", "updatedBy", "updatedAt",
    ],
    "overrides": ["resourceId", "tagKey", "tagValue", "source", "note", "updatedBy", "updatedAt"],
}
REQUIRED_COLUMNS = {
    "dimensions": ("key", "name", "description", "status"),
    "rules": (
        "ruleId", "tagKey", "name", "effect", "tagValue", "priority", "status",
        "effectiveFrom", "effectiveTo", "conditions",
    ),
    "overrides": ("resourceId", "tagKey", "tagValue", "source", "note"),
}
EDITABLE_COLUMNS = {
    "dimensions": ("key", "name", "description", "status", "position", "allowedValues"),
    "rules": REQUIRED_COLUMNS["rules"],
    "overrides": REQUIRED_COLUMNS["overrides"],
}
SHEET_TITLES = {"dimensions": "Dimensions", "rules": "Rules", "overrides": "Overrides"}

_TAG_KEY = re.compile(r"[\w.:/@-]{1,120}")
_ISO_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[ T]00:00(?::00(?:\.0+)?)?)?")
# OWASP CSV-injection prefixes. Export guards them with a leading apostrophe
# and import strips exactly that apostrophe, so CSV stays lossless.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_FIELD_HINTS = (
    ("tagKey", "tagKey"), ("tagValue", "tagValue"), ("priority", "priority"),
    ("effectiveFrom", "effectiveFrom"), ("effect ", "effect"), ("status", "status"),
    ("condition", "conditions"), ("name", "name"),
)
_OPERATOR_LABELS = {
    "equals": "equals", "not_equals": "not equals", "contains": "contains",
    "starts_with": "starts with", "matches": "matches", "in": "in",
    "exists": "exists", "not_exists": "does not exist",
}


class ConfigProblems:
    """Collects located errors and warnings; lists are capped, counts are not."""

    def __init__(self) -> None:
        self.errors: list[dict[str, str]] = []
        self.warnings: list[dict[str, str]] = []
        self.error_count = 0
        self.warning_count = 0

    def error(self, section: str, location: str, message: str, field: str = "") -> None:
        self.error_count += 1
        if len(self.errors) < MAX_PROBLEMS:
            self.errors.append(
                {"section": section, "location": location, "field": field, "message": message}
            )

    def warn(self, section: str, location: str, message: str, field: str = "") -> None:
        self.warning_count += 1
        if len(self.warnings) < MAX_PROBLEMS:
            self.warnings.append(
                {"section": section, "location": location, "field": field, "message": message}
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "errors": self.errors,
            "warnings": self.warnings,
            "errorCount": self.error_count,
            "warningCount": self.warning_count,
        }


class VirtualTagConfigError(ValueError):
    """The upload or change is invalid; carries the collected problems."""

    def __init__(self, message: str, problems: ConfigProblems | None = None) -> None:
        super().__init__(message)
        self.problems = problems or ConfigProblems()


class VirtualTagConfigConflict(ValueError):
    """State moved since the dry run, or a rollback found later edits."""

    def __init__(self, message: str, conflicts: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.conflicts = conflicts or []


# ---------------------------------------------------------------------------
# Value helpers
# ---------------------------------------------------------------------------

def _text(value: Any) -> str:
    """Cell/JSON value as text, without inventing precision or time."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        if (value.hour, value.minute, value.second, value.microsecond) == (0, 0, 0, 0):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _parse_int(value: Any) -> int | None:
    """None for blank; ValueError for anything that is not a whole number."""
    text = _text(value).strip()
    if not text:
        return None
    number = float(text)
    if not number.is_integer():
        raise ValueError(text)
    return int(number)


def _parse_date(
    value: Any, problems: ConfigProblems, section: str, location: str, field: str
) -> str | None:
    text = _text(value).strip()
    if not text:
        return None
    match = _ISO_DATE.fullmatch(text)
    if match:
        try:
            return date.fromisoformat(match.group(1)).isoformat()
        except ValueError:
            pass
    problems.error(section, location, f"{field} must be a date in YYYY-MM-DD format.", field)
    return None


def _field_for(message: str) -> str:
    for needle, field in _FIELD_HINTS:
        if needle in message:
            return field
    return ""


def parse_allowed_values(value: Any) -> list[str] | None:
    """Closed value list from a cell/JSON value.

    Accepts a JSON array string, a comma/semicolon/newline-separated string,
    or a real list. Blank/None means open vocabulary (None). Members are
    stripped, de-duplicated case-insensitively (first spelling wins), capped
    at 500. Raises ValueError on a non-list JSON value.
    """
    if value is None:
        return None
    if isinstance(value, list):
        raw_members: list[Any] = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        # Anything that looks like JSON (array, object or quoted string) is
        # parsed as JSON and must be an array; only plain text is split.
        if text[0] in '[{"':
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as error:
                raise ValueError(f"allowedValues must be a JSON array ({error.msg}).")
            if not isinstance(parsed, list):
                raise ValueError(f"allowedValues must be a JSON array of strings ({text[:40]}).")
            raw_members = parsed
        else:
            raw_members = re.split(r"[,;\n]+", text)
    else:
        raise ValueError("allowedValues must be a JSON array of strings.")
    seen: set[str] = set()
    members: list[str] = []
    for entry in raw_members:
        member = _text(entry).strip()
        if not member or member.lower() in seen:
            continue
        seen.add(member.lower())
        members.append(member)
        if len(members) >= 500:
            break
    return members or None


def allowed_set(values: Any) -> set[str] | None:
    """Lower-cased membership set from stored allowed_values (JSON or list)."""
    if values is None:
        return None
    if isinstance(values, str):
        text = values.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return None
        values = parsed
    if not isinstance(values, list):
        return None
    members = {_text(entry).strip().lower() for entry in values}
    members.discard("")
    return members or None


def _allowed_values(value: Any) -> list[str] | None:
    """Stored allowed_values (JSON text, list, or NULL) as a list or None.

    Shared with the legacy editor store so both read paths agree; the
    canonical writer is ``parse_allowed_values``.
    """
    if value is None:
        return None
    if isinstance(value, list):
        members = [str(entry).strip() for entry in value]
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(parsed, list):
            return None
        members = [str(entry).strip() for entry in parsed]
    members = [member for member in members if member]
    return members or None


def value_allowed(dimension: Mapping[str, Any] | None, value: str) -> bool:
    """True when the value may be assigned for the dimension.

    Open vocabulary (no allowedValues) allows everything; a blank value is
    the caller's problem (required-field checks run separately), not this
    gate's. Exclusion rules with a blank target suppress every assignment
    and always pass.
    """
    if not value.strip():
        return True
    allowed = allowed_set((dimension or {}).get("allowedValues"))
    if allowed is None:
        return True
    return value.strip().lower() in allowed


def _comparable(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)


def strip_to_fields(section: str, item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    return {field: item.get(field) for field in SECTION_FIELDS[section]}


def is_generalized(conditions: dict[str, Any]) -> bool:
    return "combinator" in conditions or "groups" in conditions or "conditions" in conditions


def dimension_sort_key(item: dict[str, Any]) -> tuple[int, int, str, str]:
    """Ordered dimensions first (by position), then unordered ones by name."""
    position = int(item.get("position") or 0)
    return (
        0 if position > 0 else 1,
        position,
        str(item.get("name") or "").lower(),
        str(item.get("key") or "").lower(),
    )


def sort_rules(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per dimension, in evaluation order: lowest priority first, and among
    equal priorities the rule the engine lets win (highest ruleId) first."""
    by_id = sorted(rules, key=lambda item: str(item.get("ruleId") or ""), reverse=True)
    return sorted(
        by_id,
        key=lambda item: (str(item.get("tagKey") or "").strip().lower(), int(item.get("priority") or 0)),
    )


# ---------------------------------------------------------------------------
# Normalization (one item at a time, with located problems)
# ---------------------------------------------------------------------------

def normalize_dimension(
    raw: dict[str, Any], location: str, problems: ConfigProblems
) -> dict[str, Any] | None:
    section = "dimensions"
    before = problems.error_count
    key = _text(raw.get("key")).strip()
    if not key or not _TAG_KEY.fullmatch(key):
        problems.error(
            section, location,
            "key must be 1-120 tag-safe characters (letters, digits, _ . : / @ -).", "key",
        )
    status = _text(raw.get("status")).strip().lower() or "active"
    if status not in ("active", "inactive"):
        problems.error(section, location, "status must be active or inactive.", "status")
    try:
        position = _parse_int(raw.get("position"))
        if position is not None and position < 0:
            raise ValueError(position)
    except ValueError:
        problems.error(section, location, "position must be a whole number of 0 or more.", "position")
        position = None
    try:
        allowed_values = parse_allowed_values(raw.get("allowedValues"))
    except ValueError as error:
        problems.error(section, location, str(error), "allowedValues")
        allowed_values = None
    if problems.error_count != before:
        return None
    return {
        "key": key,
        "name": _text(raw.get("name")).strip() or key,
        "description": _text(raw.get("description")),
        "status": status,
        # None means "keep the current position" (new dimensions get 0).
        "position": position,
        "allowedValues": allowed_values,
    }


def condition_warnings(conditions: dict[str, Any]) -> list[str]:
    """Advisory checks the evaluator tolerates but an admin probably did not mean."""
    if not isinstance(conditions, dict) or not is_generalized(conditions):
        return []
    found: list[str] = []

    def walk(group: dict[str, Any]) -> None:
        members = [item for item in group.get("conditions", []) if isinstance(item, dict)]
        children = [item for item in group.get("groups", []) if isinstance(item, dict)]
        if not members and not children:
            found.append("An empty condition group never matches.")
        for item in members:
            if item.get("operator", "equals") in ("exists", "not_exists"):
                continue
            value = item.get("values", item.get("value"))
            empty = value is None or (
                isinstance(value, list) and not any(_text(entry).strip() for entry in value)
            ) or (not isinstance(value, list) and not _text(value).strip())
            if empty:
                found.append(f"A condition on {item.get('field')} has an empty value.")
        for child in children:
            walk(child)

    walk(conditions)
    return list(dict.fromkeys(found))


def normalize_rule(
    raw: dict[str, Any], location: str, problems: ConfigProblems
) -> dict[str, Any] | None:
    section = "rules"
    before = problems.error_count
    rule_id = _text(raw.get("ruleId")).strip()
    if len(rule_id) > 200:
        problems.error(section, location, "ruleId must be at most 200 characters.", "ruleId")
    conditions: Any = raw.get("conditions")
    if isinstance(conditions, str):
        text = conditions.strip()
        try:
            conditions = json.loads(text) if text else {}
        except json.JSONDecodeError as error:
            problems.error(section, location, f"conditions must be valid JSON ({error.msg}).", "conditions")
            return None
    if not isinstance(conditions, dict):
        problems.error(section, location, "conditions must be a JSON object.", "conditions")
        return None
    try:
        priority = _parse_int(raw.get("priority"))
    except ValueError:
        problems.error(section, location, "priority must be an integer.", "priority")
        return None
    candidate = {
        "ruleId": rule_id or None,
        "name": _text(raw.get("name")),
        "tagKey": _text(raw.get("tagKey")).strip(),
        "tagValue": _text(raw.get("tagValue")),
        "effect": _text(raw.get("effect")).strip().lower() or "include",
        "priority": 100 if priority is None else priority,
        "status": _text(raw.get("status")).strip().lower() or "active",
        "effectiveFrom": _parse_date(raw.get("effectiveFrom"), problems, section, location, "effectiveFrom"),
        "effectiveTo": _parse_date(raw.get("effectiveTo"), problems, section, location, "effectiveTo"),
        "conditions": conditions,
    }
    # The same validator the single-rule editor uses, so anything Flux saved
    # can be exported and imported again.
    for message in validate_rule(candidate):
        problems.error(section, location, message, _field_for(message))
    for message in condition_warnings(conditions):
        problems.warn(section, location, message, "conditions")
    return candidate if problems.error_count == before else None


def normalize_override(
    raw: dict[str, Any], location: str, problems: ConfigProblems
) -> dict[str, Any] | None:
    section = "overrides"
    before = problems.error_count
    # Same normalization as POST /api/virtual-tags/overrides/import.
    resource_id = _text(raw.get("resourceId")).strip().lower()
    tag_key = _text(raw.get("tagKey")).strip()
    tag_value = _text(raw.get("tagValue")).strip()
    source = _text(raw.get("source")).strip().lower() or "imported"
    if not resource_id:
        problems.error(section, location, "resourceId is required.", "resourceId")
    elif not resource_id.startswith("/subscriptions/"):
        problems.warn(section, location, "resourceId does not look like an Azure resource ID.", "resourceId")
    if not tag_key or not _TAG_KEY.fullmatch(tag_key):
        problems.error(section, location, "tagKey must be 1-120 tag-safe characters.", "tagKey")
    if not tag_value:
        problems.error(
            section, location,
            "tagValue is required. To delete an override, leave its row out and import in replace mode.",
            "tagValue",
        )
    if source not in ("manual", "imported"):
        problems.error(section, location, "source must be manual or imported.", "source")
    if problems.error_count != before:
        return None
    return {
        "resourceId": resource_id,
        "tagKey": tag_key,
        "tagValue": tag_value,
        "source": source,
        "note": _text(raw.get("note")),
    }


_NORMALIZERS = {
    "dimensions": normalize_dimension,
    "rules": normalize_rule,
    "overrides": normalize_override,
}


def normalize_document(raw: dict[str, Any], problems: ConfigProblems) -> dict[str, Any]:
    """Parsed upload -> normalized items per section, each with ``_location``."""
    document: dict[str, Any] = {"sections": list(raw.get("sections") or [])}
    for section in document["sections"]:
        items = []
        for location, item in raw.get(section, []):
            normalized = _NORMALIZERS[section](item, location, problems)
            if normalized is not None:
                normalized["_location"] = location
                items.append(normalized)
        document[section] = items
    return document


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def detect_format(fmt: str, file_name: str) -> str:
    fmt = (fmt or "").strip().lower()
    if not fmt and "." in (file_name or ""):
        fmt = file_name.rsplit(".", 1)[-1].strip().lower()
    return fmt


def parse_upload(content: bytes, fmt: str, problems: ConfigProblems) -> dict[str, Any] | None:
    """Raw upload -> {"sections": [...], section: [(location, raw_item)]}."""
    if len(content) > MAX_UPLOAD_BYTES:
        problems.error("file", "", f"The file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
        return None
    if not content.strip():
        problems.error("file", "", "The file is empty.")
        return None
    if fmt == "json":
        return _parse_json(content, problems)
    if fmt == "csv":
        return _parse_csv(content, problems)
    if fmt == "xlsx":
        return _parse_xlsx(content, problems)
    problems.error("file", "", "Unsupported format. Upload a .json, .csv or .xlsx file.")
    return None


def _parse_json(content: bytes, problems: ConfigProblems) -> dict[str, Any] | None:
    try:
        document = json.loads(content.decode("utf-8-sig"))
    except UnicodeDecodeError:
        problems.error("file", "", "JSON files must be UTF-8 encoded.")
        return None
    except json.JSONDecodeError as error:
        problems.error("file", f"line {error.lineno}", f"The file is not valid JSON: {error.msg}.")
        return None
    if not isinstance(document, dict):
        problems.error("file", "", "The file must contain a JSON object.")
        return None
    declared = document.get("format")
    if declared is not None and declared != CONFIG_FORMAT:
        problems.error("file", "format", f"format must be {CONFIG_FORMAT!r}.")
        return None
    version = document.get("schemaVersion")
    if version is None:
        problems.warn("file", "schemaVersion", "schemaVersion is missing; reading the file as version 1.")
    elif isinstance(version, bool) or version != SCHEMA_VERSION:
        problems.error(
            "file", "schemaVersion",
            f"schemaVersion {version!r} is not supported; this Flux reads version {SCHEMA_VERSION}.",
        )
        return None
    result: dict[str, Any] = {"sections": []}
    for section in SECTIONS:
        if section not in document:
            continue
        items = document[section]
        if not isinstance(items, list):
            problems.error(section, section, f"{section} must be a list.")
            continue
        if len(items) > MAX_ITEMS_PER_SECTION:
            problems.error(section, section, f"At most {MAX_ITEMS_PER_SECTION} {section} per import.")
            continue
        entries = []
        for index, item in enumerate(items):
            location = f"{section}[{index}]"
            if not isinstance(item, dict):
                problems.error(section, location, "Each item must be a JSON object.")
                continue
            entries.append((location, item))
        result["sections"].append(section)
        result[section] = entries
    if not result["sections"] and not problems.error_count:
        problems.error("file", "", "The file has no dimensions, rules or overrides section.")
        return None
    return result


def _section_for_header(header: list[str]) -> str | None:
    lowered = {cell.strip().lower() for cell in header}
    if "resourceid" in lowered:
        return "overrides"
    if "ruleid" in lowered or "conditions" in lowered:
        return "rules"
    if {"key", "name"} <= lowered:
        return "dimensions"
    return None


def _map_columns(
    section: str, header: list[str], problems: ConfigProblems, location: str
) -> dict[int, str] | None:
    known = {column.lower(): column for column in TABLE_COLUMNS[section]}
    editable = set(EDITABLE_COLUMNS[section])
    mapping: dict[int, str] = {}
    seen: set[str] = set()
    for index, cell in enumerate(header):
        name = cell.strip()
        if not name:
            continue
        column = known.get(name.lower())
        if column is None:
            problems.warn(section, location, f"Column {name!r} is not recognized and was ignored.")
            continue
        if column in seen:
            problems.error(section, location, f"Column {column!r} appears more than once.")
            return None
        seen.add(column)
        if column in editable:
            mapping[index] = column
    missing = [column for column in REQUIRED_COLUMNS[section] if column not in seen]
    if missing:
        problems.error(
            section, location,
            "Missing column(s): " + ", ".join(missing) + ". Start from a Flux export to keep every column.",
        )
        return None
    return mapping


def _unguard_csv(value: str) -> str:
    if len(value) > 1 and value[0] == "'" and value[1] in "".join(_CSV_FORMULA_PREFIXES):
        return value[1:]
    return value


def _guard_csv(value: str) -> str:
    return "'" + value if value.startswith(_CSV_FORMULA_PREFIXES) else value


def _parse_csv(content: bytes, problems: ConfigProblems) -> dict[str, Any] | None:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        problems.error("file", "", "CSV files must be UTF-8 encoded.")
        return None
    try:
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error as error:
        problems.error("file", "", f"The CSV could not be read: {error}.")
        return None
    if not rows:
        problems.error("file", "", "The file is empty.")
        return None
    header = [cell.strip() for cell in rows[0]]
    section = _section_for_header(header)
    if section is None:
        problems.error(
            "file", "row 1",
            "Unrecognized columns. Start from a Flux export: rules have ruleId and "
            "conditions, overrides have resourceId, dimensions have key and name.",
        )
        return None
    columns = _map_columns(section, header, problems, "row 1")
    if columns is None:
        return None
    entries = []
    for number, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) > len(header) and any(cell.strip() for cell in row[len(header):]):
            problems.error(section, f"row {number}", "The row has more cells than the header.")
            continue
        item = {
            field: _unguard_csv(row[index]) if index < len(row) else ""
            for index, field in columns.items()
        }
        entries.append((f"row {number}", item))
    if len(entries) > MAX_ITEMS_PER_SECTION:
        problems.error(section, "", f"At most {MAX_ITEMS_PER_SECTION} {section} per import.")
        return None
    return {"sections": [section], section: entries}


def _parse_xlsx(content: bytes, problems: ConfigProblems) -> dict[str, Any] | None:
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - openpyxl raises many types for a damaged or foreign file
        problems.error("file", "", "The file is not a readable .xlsx workbook.")
        return None
    result: dict[str, Any] = {"sections": []}
    try:
        sheets = {sheet.title.strip().lower(): sheet for sheet in workbook.worksheets}
        for section in SECTIONS:
            sheet = sheets.get(section)
            if sheet is None:
                continue
            rows = sheet.iter_rows(values_only=True)
            header_row = next(rows, None)
            if header_row is None:
                problems.warn(section, sheet.title, f"Sheet {sheet.title!r} is empty and was ignored.")
                continue
            header = [_text(cell).strip() for cell in header_row]
            columns = _map_columns(section, header, problems, f"{sheet.title}!1")
            if columns is None:
                continue
            entries = []
            for number, row in enumerate(rows, start=2):
                values = list(row)
                if not any(_text(value).strip() for value in values):
                    continue
                item = {
                    field: _text(values[index]) if index < len(values) else ""
                    for index, field in columns.items()
                }
                entries.append((f"{sheet.title}!{number}", item))
                if len(entries) > MAX_ITEMS_PER_SECTION:
                    problems.error(section, sheet.title, f"At most {MAX_ITEMS_PER_SECTION} {section} per import.")
                    break
            result["sections"].append(section)
            result[section] = entries
    finally:
        workbook.close()
    if not result["sections"] and not problems.error_count:
        problems.error("file", "", "The workbook has no Dimensions, Rules or Overrides sheet.")
        return None
    return result


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def export_document(
    state: dict[str, list[dict[str, Any]]],
    *,
    sections: list[str] | tuple[str, ...] = SECTIONS,
    exported_by: str = "",
    exported_at: str = "",
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "format": CONFIG_FORMAT,
        "schemaVersion": SCHEMA_VERSION,
        "exportedAt": exported_at,
        "exportedBy": exported_by,
    }
    if "dimensions" in sections:
        document["dimensions"] = [
            {
                **strip_to_fields("dimensions", item),
                "version": item.get("version"),
                "updatedBy": item.get("updatedBy") or "",
                "updatedAt": item.get("updatedAt"),
            }
            for item in sorted(state.get("dimensions", []), key=dimension_sort_key)
        ]
    if "rules" in sections:
        document["rules"] = [
            {
                **strip_to_fields("rules", item),
                "version": item.get("version"),
                "updatedBy": item.get("updatedBy") or "",
                "updatedAt": item.get("updatedAt"),
            }
            for item in sort_rules(state.get("rules", []))
        ]
    if "overrides" in sections:
        document["overrides"] = [
            {
                **strip_to_fields("overrides", item),
                "updatedBy": item.get("updatedBy") or "",
                "updatedAt": item.get("updatedAt"),
            }
            for item in sorted(
                state.get("overrides", []),
                key=lambda entry: (str(entry.get("resourceId") or "").lower(), str(entry.get("tagKey") or "")),
            )
        ]
    return document


def conditions_summary(conditions: Any) -> str:
    """Human-readable condition text for spreadsheets (never parsed back)."""
    if not isinstance(conditions, dict):
        return ""
    if is_generalized(conditions):
        return _group_summary(conditions)
    parts = []
    for key, value in conditions.items():
        if isinstance(value, dict):
            rendered = "; ".join(
                f"{tag} in [{', '.join(_text(item) for item in items)}]"
                if isinstance(items, list) else f"{tag} = {_text(items)}"
                for tag, items in value.items()
            )
            parts.append(f"{key} {rendered}")
        elif isinstance(value, list):
            parts.append(f"{key} [{', '.join(_text(item) for item in value)}]")
        else:
            parts.append(f"{key} {_text(value)}")
    return "; ".join(parts)


def _condition_summary(condition: dict[str, Any]) -> str:
    field = _text(condition.get("field"))
    if field == "nativeTag":
        field = f"tag {_text(condition.get('key'))}"
    operator = _text(condition.get("operator")) or "equals"
    label = _OPERATOR_LABELS.get(operator, operator)
    if operator in ("exists", "not_exists"):
        return f"{field} {label}"
    value = condition.get("values", condition.get("value"))
    if isinstance(value, list):
        rendered = "[" + ", ".join(_text(item) for item in value) + "]"
    else:
        rendered = f"'{_text(value)}'"
    return f"{field} {label} {rendered}"


def _group_summary(group: dict[str, Any]) -> str:
    joiner = " OR " if _text(group.get("combinator")).lower() == "or" else " AND "
    parts = [
        _condition_summary(item) for item in group.get("conditions", []) if isinstance(item, dict)
    ] + [
        f"({_group_summary(item)})" for item in group.get("groups", []) if isinstance(item, dict)
    ]
    return joiner.join(parts) if parts else "(empty group)"


def table_rows(section: str, items: list[dict[str, Any]]) -> list[list[Any]]:
    rows = []
    for item in items:
        row: list[Any] = []
        for column in TABLE_COLUMNS[section]:
            if column == "conditions":
                value: Any = json.dumps(item.get("conditions") or {}, sort_keys=True, ensure_ascii=False)
            elif column == "conditionsSummary":
                value = conditions_summary(item.get("conditions"))
            elif column == "allowedValues":
                members = item.get("allowedValues")
                value = "" if members is None else json.dumps(list(members), ensure_ascii=False)
            else:
                value = item.get(column)
            row.append("" if value is None else value)
        rows.append(row)
    return rows


def to_csv(section: str, items: list[dict[str, Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(TABLE_COLUMNS[section])
    for row in table_rows(section, items):
        writer.writerow([_guard_csv(_text(value)) for value in row])
    # BOM so Excel reads UTF-8 instead of the ANSI code page.
    return ("﻿" + buffer.getvalue()).encode("utf-8")


def to_xlsx(document: dict[str, Any]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font

    workbook = Workbook(write_only=True)
    about = workbook.create_sheet("About")
    bold = Font(bold=True)
    for label, value in (
        ("Flux virtual-tag configuration", ""),
        ("format", document.get("format")),
        ("schemaVersion", document.get("schemaVersion")),
        ("exportedAt", document.get("exportedAt")),
        ("exportedBy", document.get("exportedBy")),
        ("", ""),
        ("How to edit", "Change the Dimensions, Rules and Overrides sheets and keep their header rows."),
        ("", "conditions is JSON. conditionsSummary, version, updatedBy and updatedAt are ignored on import."),
        ("", "Leave ruleId blank for a new rule. Rule priority is the evaluation order (lowest number wins)."),
        ("", "Import in merge mode to add and update. Replace mode also removes items missing from a sheet."),
    ):
        label_cell = WriteOnlyCell(about, value=label)
        label_cell.font = bold
        about.append([label_cell, WriteOnlyCell(about, value=value)])
    widths = {"conditions": 60, "conditionsSummary": 60, "resourceId": 70, "note": 40, "description": 40}
    for section in SECTIONS:
        if section not in document:
            continue
        sheet = workbook.create_sheet(SHEET_TITLES[section])
        columns = TABLE_COLUMNS[section]
        for index, column in enumerate(columns):
            letter = chr(ord("A") + index)
            sheet.column_dimensions[letter].width = widths.get(column, 18)
        sheet.freeze_panes = "A2"
        header = []
        for column in columns:
            cell = WriteOnlyCell(sheet, value=column)
            cell.font = bold
            header.append(cell)
        sheet.append(header)
        for row in table_rows(section, document[section]):
            cells = []
            for value in row:
                if isinstance(value, str):
                    cell = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value))
                    # A string is always a string: never let "=..." become a formula.
                    cell.data_type = "s"
                else:
                    cell = WriteOnlyCell(sheet, value=value)
                cells.append(cell)
            sheet.append(cells)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Fingerprints
# ---------------------------------------------------------------------------

def _section_digest(digest: Any, section: str, items: list[dict[str, Any]]) -> None:
    digest.update(section.encode("utf-8"))
    lines = sorted(
        json.dumps(strip_to_fields(section, item), sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)
        for item in items
    )
    for line in lines:
        digest.update(b"\n")
        digest.update(line.encode("utf-8"))
    digest.update(b"\x00")


def state_fingerprint(state: dict[str, list[dict[str, Any]]], sections: list[str]) -> str:
    """Digest of the current configuration for the sections an import touches."""
    digest = hashlib.sha256()
    for section in SECTIONS:
        if section in sections:
            _section_digest(digest, section, state.get(section, []))
    return digest.hexdigest()


def plan_fingerprint(document: dict[str, Any], mode: str) -> str:
    """Digest of the normalized upload plus mode, so apply == dry run."""
    digest = hashlib.sha256()
    digest.update(f"mode:{mode}".encode("utf-8"))
    for section in SECTIONS:
        if section in document.get("sections", []):
            _section_digest(digest, section, document.get(section, []))
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def _empty_section() -> dict[str, Any]:
    return {"added": [], "changed": [], "removed": [], "unchanged": 0}


def entity_label(section: str, item: dict[str, Any] | None) -> str:
    if not item:
        return ""
    if section == "dimensions":
        return str(item.get("key") or "")
    if section == "rules":
        return f"{item.get('tagKey')} · {item.get('name')}"
    return f"{item.get('resourceId')} · {item.get('tagKey')}"


def _entry(
    section: str, before: dict[str, Any] | None, after: dict[str, Any] | None, fields: list[str] | None = None
) -> dict[str, Any]:
    reference = after or before or {}
    identifier = {
        "dimensions": reference.get("key"),
        "rules": reference.get("ruleId"),
        "overrides": f"{reference.get('resourceId')}|{reference.get('tagKey')}",
    }[section]
    return {
        "id": identifier,
        "label": entity_label(section, reference),
        "before": strip_to_fields(section, before),
        "after": strip_to_fields(section, after),
        "fields": fields or [],
    }


def _classify(result: dict[str, Any], section: str, before: dict[str, Any] | None, after: dict[str, Any]) -> None:
    if before is None:
        result["added"].append(_entry(section, None, after))
        return
    fields = [
        field for field in SECTION_FIELDS[section]
        if _comparable(before.get(field)) != _comparable(after.get(field))
    ]
    if fields:
        result["changed"].append(_entry(section, before, after, fields))
    else:
        result["unchanged"] += 1


def _plan_dimensions(
    current: list[dict[str, Any]], incoming: list[dict[str, Any]], mode: str, problems: ConfigProblems
) -> dict[str, Any]:
    existing = {str(item["key"]).lower(): item for item in current}
    seen: dict[str, str] = {}
    result = _empty_section()
    for item in incoming:
        lowered = item["key"].lower()
        if lowered in seen:
            problems.error(
                "dimensions", item["_location"],
                f"Dimension {item['key']!r} appears more than once (first at {seen[lowered]}).", "key",
            )
            continue
        seen[lowered] = item["_location"]
        before = existing.get(lowered)
        position = item["position"]
        if position is None:
            position = int(before.get("position") or 0) if before else 0
        after = {
            # Keys are case-insensitive; an existing key keeps its spelling,
            # exactly like POST /api/virtual-tags/dimensions.
            "key": before["key"] if before else item["key"],
            "name": item["name"],
            "description": item["description"],
            "status": item["status"],
            "position": position,
            # None on an edit means "leave the list alone" (the form sends
            # the full list; blank clears back to open vocabulary).
            "allowedValues": item.get("allowedValues"),
        }
        _classify(result, "dimensions", before, after)
    if mode == "replace":
        for lowered, before in existing.items():
            if lowered not in seen and before.get("status") != "inactive":
                after = {**strip_to_fields("dimensions", before), "status": "inactive"}
                result["removed"].append(_entry("dimensions", before, after, ["status"]))
    return result


def _rule_name_key(item: dict[str, Any]) -> tuple[str, str]:
    return (str(item.get("tagKey") or "").strip().lower(), str(item.get("name") or "").strip().lower())


def _plan_rules(
    current: list[dict[str, Any]], incoming: list[dict[str, Any]], mode: str, problems: ConfigProblems
) -> dict[str, Any]:
    by_id = {str(rule["ruleId"]): rule for rule in current}
    by_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rule in current:
        by_name.setdefault(_rule_name_key(rule), []).append(rule)
    explicit_ids = {item["ruleId"] for item in incoming if item["ruleId"]}
    claimed: dict[str, str] = {}
    new_names: dict[tuple[str, str], str] = {}
    result = _empty_section()
    for item in incoming:
        location = item["_location"]
        rule_id = item["ruleId"]
        if rule_id:
            if rule_id in claimed:
                problems.error(
                    "rules", location,
                    f"Rule {rule_id!r} appears more than once (first at {claimed[rule_id]}).", "ruleId",
                )
                continue
            before = by_id.get(rule_id)
        else:
            # A blank ruleId matches an existing rule by dimension + name, so a
            # spreadsheet row can be edited without copying the UUID along.
            name_key = _rule_name_key(item)
            candidates = [
                rule for rule in by_name.get(name_key, [])
                if rule["ruleId"] not in explicit_ids and rule["ruleId"] not in claimed
            ]
            if len(candidates) > 1:
                problems.error(
                    "rules", location,
                    f"{len(candidates)} existing rules are named {item['name']!r} for dimension "
                    f"{item['tagKey']!r}; add the ruleId to say which one.", "ruleId",
                )
                continue
            before = candidates[0] if candidates else None
            rule_id = before["ruleId"] if before else None
            if rule_id is None:
                if name_key in new_names:
                    problems.error(
                        "rules", location,
                        f"Another new rule is named {item['name']!r} for dimension {item['tagKey']!r} "
                        f"(at {new_names[name_key]}); use distinct names or ruleIds.", "name",
                    )
                    continue
                new_names[name_key] = location
        if rule_id:
            claimed[rule_id] = location
        after = {**{field: item[field] for field in RULE_FIELDS}, "ruleId": rule_id}
        _classify(result, "rules", before, after)
    if mode == "replace":
        for rule in current:
            if rule["ruleId"] not in claimed and rule.get("status") != "inactive":
                after = {**strip_to_fields("rules", rule), "status": "inactive"}
                result["removed"].append(_entry("rules", rule, after, ["status"]))
    return result


def _override_key(item: dict[str, Any]) -> tuple[str, str]:
    return (str(item.get("resourceId") or "").lower(), str(item.get("tagKey") or ""))


def _plan_overrides(
    current: list[dict[str, Any]], incoming: list[dict[str, Any]], mode: str, problems: ConfigProblems
) -> dict[str, Any]:
    existing = {_override_key(item): item for item in current}
    seen: dict[tuple[str, str], str] = {}
    result = _empty_section()
    for item in incoming:
        key = _override_key(item)
        if key in seen:
            problems.error(
                "overrides", item["_location"],
                f"The override for {item['tagKey']!r} on {item['resourceId']} appears more than once "
                f"(first at {seen[key]}).", "resourceId",
            )
            continue
        seen[key] = item["_location"]
        # Both sides carry lower-cased IDs (normalize_override and the store's
        # state), so casing alone never counts as a change.
        before = existing.get(key)
        after = {field: item[field] for field in OVERRIDE_FIELDS}
        _classify(result, "overrides", before, after)
    if mode == "replace":
        for key, before in existing.items():
            if key not in seen:
                result["removed"].append(_entry("overrides", before, None))
    return result


def plan_import(
    state: dict[str, list[dict[str, Any]]],
    document: dict[str, Any],
    *,
    mode: str,
    problems: ConfigProblems,
) -> dict[str, Any]:
    plan: dict[str, Any] = {"mode": mode, "sections": list(document["sections"])}
    planners = {"dimensions": _plan_dimensions, "rules": _plan_rules, "overrides": _plan_overrides}
    for section in SECTIONS:
        if section in document["sections"]:
            plan[section] = planners[section](
                state.get(section, []), document.get(section, []), mode, problems
            )
    return plan


def reference_warnings(
    state: dict[str, list[dict[str, Any]]],
    document: dict[str, Any],
    plan: dict[str, Any],
    problems: ConfigProblems,
) -> None:
    """Flag assignments to unregistered or deactivated dimensions."""
    registered = {str(item["key"]).lower(): item.get("status") for item in state.get("dimensions", [])}
    allowed: dict[str, set[str] | None] = {
        str(item["key"]).lower(): allowed_set(item.get("allowedValues"))
        for item in state.get("dimensions", [])
    }
    for status in ("added", "changed", "removed"):
        for entry in plan.get("dimensions", {}).get(status, []):
            after = entry["after"]
            registered[str(after["key"]).lower()] = after["status"]
            # A removal keeps the old list out of the map; an edit replaces it.
            if status == "removed" or after.get("status") == "inactive":
                allowed.pop(str(after["key"]).lower(), None)
            else:
                allowed[str(after["key"]).lower()] = allowed_set(after.get("allowedValues"))
    unregistered: dict[str, int] = {}
    inactive: dict[str, int] = {}
    for section in ("rules", "overrides"):
        for item in document.get(section, []):
            if section == "rules" and item.get("status") != "active":
                continue
            key = str(item.get("tagKey") or "")
            status = registered.get(key.lower())
            if status is None:
                unregistered[key] = unregistered.get(key, 0) + 1
            elif status == "inactive":
                inactive[key] = inactive.get(key, 0) + 1
            value = str(item.get("tagValue") or "")
            members = allowed.get(key.lower())
            if value and members is not None and value.strip().lower() not in members:
                location = item.get("_location") or key
                problems.error(
                    section, location,
                    f"Value {value!r} is not in dimension {key!r}'s allowed values.",
                    "tagValue",
                )
    for key, count in sorted(unregistered.items()):
        problems.warn(
            "dimensions", key,
            f"Dimension {key!r} is not registered; {count} assignment(s) will show it as a discovered dimension.",
            "tagKey",
        )
    for key, count in sorted(inactive.items()):
        problems.warn(
            "dimensions", key,
            f"Dimension {key!r} is inactive but {count} active assignment(s) still target it.",
            "tagKey",
        )


def plan_summary(plan: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {
        section: {
            "added": len(plan[section]["added"]),
            "changed": len(plan[section]["changed"]),
            "removed": len(plan[section]["removed"]),
            "unchanged": int(plan[section]["unchanged"]),
        }
        for section in SECTIONS
        if section in plan
    }


def plan_entries(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Write order: dimensions, then rules, then overrides."""
    entries = []
    for section in SECTIONS:
        if section not in plan:
            continue
        for status in ("added", "changed", "removed"):
            for entry in plan[section][status]:
                entries.append(
                    {"entity": SECTION_ENTITIES[section], "before": entry["before"], "after": entry["after"]}
                )
    return entries


def plan_has_changes(plan: dict[str, Any]) -> bool:
    return bool(plan_entries(plan))


def plan_for_response(plan: dict[str, Any], limit: int = DIFF_ENTRY_LIMIT) -> dict[str, Any]:
    response: dict[str, Any] = {}
    for section in SECTIONS:
        if section not in plan:
            continue
        data = plan[section]
        response[section] = {
            "added": data["added"][:limit],
            "changed": data["changed"][:limit],
            "removed": data["removed"][:limit],
            "counts": {
                "added": len(data["added"]),
                "changed": len(data["changed"]),
                "removed": len(data["removed"]),
                "unchanged": int(data["unchanged"]),
            },
            "truncated": any(len(data[status]) > limit for status in ("added", "changed", "removed")),
        }
    return response


def changes_summary(changes: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Counts for change sets that were not planned from an upload."""
    summary: dict[str, dict[str, int]] = {}
    for change in changes:
        section = ENTITY_SECTIONS[change["entity"]]
        counts = summary.setdefault(section, {"added": 0, "changed": 0, "removed": 0, "unchanged": 0})
        if change.get("before") is None:
            counts["added"] += 1
        elif change.get("after") is None:
            counts["removed"] += 1
        else:
            counts["changed"] += 1
    return summary


def reordered_priorities(rules_in_order: list[dict[str, Any]]) -> list[int]:
    """Priorities for rules listed highest precedence first.

    Reuses the rules' own priority values where possible so a reorder moves
    as few numbers as it can, and makes them strictly increasing so the new
    order never depends on the ruleId tie-break.
    """
    count = len(rules_in_order)
    if count > 1000:
        raise ValueError("A dimension can order at most 1000 rules.")
    values = sorted(int(rule.get("priority") or 100) for rule in rules_in_order)
    result: list[int] = []
    previous = 0
    for value in values:
        value = max(value, previous + 1)
        result.append(value)
        previous = value
    if result and result[-1] > 1000:
        step = max(1, min(10, 1000 // count))
        result = [step * (index + 1) for index in range(count)]
    return result


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------

def _entity_key(entity: str, item: dict[str, Any]) -> Any:
    if entity == "dimension":
        return str(item.get("key") or "").lower()
    if entity == "rule":
        return str(item.get("ruleId") or "")
    return _override_key(item)


def rollback_plan(
    state: dict[str, list[dict[str, Any]]], changes: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a change set into restorable changes and conflicts.

    Same optimistic-concurrency contract as POST
    /api/virtual-tags/overrides/rollback: an item is restored only while it
    still holds the value the change set wrote, so later edits are never
    overwritten. Overrides compare value and source (as that endpoint
    compares the value); rules and dimensions compare every field.
    """
    index = {
        "dimension": {_entity_key("dimension", item): item for item in state.get("dimensions", [])},
        "rule": {_entity_key("rule", item): item for item in state.get("rules", [])},
        "override": {_entity_key("override", item): item for item in state.get("overrides", [])},
    }
    restorable: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for change in changes:
        entity = change["entity"]
        section = ENTITY_SECTIONS[entity]
        reference = change.get("after") or change.get("before") or {}
        current = strip_to_fields(section, index[entity].get(_entity_key(entity, reference)))
        expected = change.get("after")
        if expected is None:
            same = current is None
        elif current is None:
            same = False
        elif entity == "override":
            same = (
                current["tagValue"] == expected.get("tagValue")
                and current["source"] == expected.get("source")
            )
        else:
            same = all(
                _comparable(current.get(field)) == _comparable(expected.get(field))
                for field in SECTION_FIELDS[section]
            )
        if same:
            restorable.append(change)
        else:
            conflicts.append(
                {
                    "entity": entity,
                    "label": entity_label(section, reference),
                    "expected": expected,
                    "current": current,
                }
            )
    return restorable, conflicts


# ---------------------------------------------------------------------------
# Impact
# ---------------------------------------------------------------------------

def proposed_configuration(
    state: dict[str, list[dict[str, Any]]], plan: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rules = {str(rule["ruleId"]): rule for rule in state.get("rules", [])}
    added_rules = []
    if "rules" in plan:
        added_rules = [entry["after"] for entry in plan["rules"]["added"]]
        for status in ("changed", "removed"):
            for entry in plan["rules"][status]:
                rules[str(entry["before"]["ruleId"])] = entry["after"]
    overrides = {_override_key(item): item for item in state.get("overrides", [])}
    if "overrides" in plan:
        for status in ("added", "changed"):
            for entry in plan["overrides"][status]:
                overrides[_override_key(entry["after"])] = entry["after"]
        for entry in plan["overrides"]["removed"]:
            overrides.pop(_override_key(entry["before"]), None)
    return list(rules.values()) + added_rules, list(overrides.values())


def _keyed(resolved: dict[str, dict[str, str]], keys: dict[str, str]) -> dict[str, dict[str, str]]:
    # First spelling wins, like the showback report's case-insensitive lookup.
    keyed: dict[str, dict[str, str]] = {}
    for key, value in resolved.items():
        lowered = key.lower()
        if lowered in keys and lowered not in keyed:
            keyed[lowered] = value
    return keyed


def compute_impact(
    state: dict[str, list[dict[str, Any]]],
    plan: dict[str, Any],
    resources: list[dict[str, Any]] | None,
    today: date,
    *,
    sample_limit: int = IMPACT_SAMPLE_LIMIT,
) -> dict[str, Any]:
    """Matched-resource impact of a plan on current inventory.

    Effective values are resolved with ``effective_tags`` before and after
    the plan, so precedence (overrides > rules > native tags), exclusions and
    effective dates count exactly as they do in reports. Only dimensions the
    plan touches are compared. Rule entries also gain matchedBefore/After:
    the number of inventory resources their conditions match.
    """
    rule_changes = [
        entry for status in ("added", "changed", "removed")
        for entry in plan.get("rules", {}).get(status, [])
    ]
    override_changes = [
        entry for status in ("added", "changed", "removed")
        for entry in plan.get("overrides", {}).get(status, [])
    ]
    keys: dict[str, str] = {}
    override_resources: set[str] = set()
    for entry in rule_changes:
        for side in (entry["before"], entry["after"]):
            if side:
                keys.setdefault(str(side["tagKey"]).strip().lower(), str(side["tagKey"]).strip())
    for entry in override_changes:
        for side in (entry["before"], entry["after"]):
            if side:
                keys.setdefault(str(side["tagKey"]).strip().lower(), str(side["tagKey"]).strip())
                override_resources.add(str(side["resourceId"]).lower())
    impact: dict[str, Any] = {
        "inventoryAvailable": resources is not None,
        "inventoryResources": len(resources or []),
        "resourcesChanged": 0,
        "changedMonthlyCost": 0.0,
        # Changed resources with no cost data; their cost is unknown, so it
        # is left out of changedMonthlyCost rather than counted as zero.
        "changedWithoutCost": 0,
        "overridesOutsideInventory": 0,
        "byDimension": [],
        "sample": [],
    }
    if resources is None or not keys:
        return impact

    matches: dict[str, list[int]] = {}

    def matched(conditions: dict[str, Any]) -> list[int]:
        cache_key = _comparable(conditions)
        if cache_key not in matches:
            matches[cache_key] = [
                index for index, resource in enumerate(resources)
                if rule_matches(conditions or {}, resource)
            ]
        return matches[cache_key]

    for entry in rule_changes[:RULE_MATCH_COUNT_LIMIT]:
        entry["matchedBefore"] = len(matched(entry["before"]["conditions"])) if entry["before"] else None
        entry["matchedAfter"] = len(matched(entry["after"]["conditions"])) if entry["after"] else None

    def by_resource(rules: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
        buckets: dict[int, list[dict[str, Any]]] = {}
        for rule in rules:
            if str(rule.get("tagKey") or "").strip().lower() not in keys or not rule_active(rule, today):
                continue
            for index in matched(rule.get("conditions") or {}):
                buckets.setdefault(index, []).append(rule)
        return buckets

    def overrides_by_resource(overrides: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in overrides:
            if str(item.get("tagKey") or "").strip().lower() in keys:
                grouped.setdefault(str(item["resourceId"]).lower(), []).append(item)
        return grouped

    proposed_rules, proposed_overrides = proposed_configuration(state, plan)
    current_buckets = by_resource(state.get("rules", []))
    proposed_buckets = by_resource(proposed_rules)
    current_overrides = overrides_by_resource(state.get("overrides", []))
    new_overrides = overrides_by_resource(proposed_overrides)
    positions = {str(resource["resourceId"]).lower(): index for index, resource in enumerate(resources)}
    candidates = set(current_buckets) | set(proposed_buckets)
    for resource_id in override_resources:
        index = positions.get(resource_id)
        if index is None:
            impact["overridesOutsideInventory"] += 1
        else:
            candidates.add(index)

    stats: dict[str, dict[str, Any]] = {}
    for index in sorted(candidates):
        resource = resources[index]
        resource_id = str(resource["resourceId"]).lower()
        before = _keyed(
            effective_tags(resource, current_buckets.get(index, []), current_overrides.get(resource_id, []), today),
            keys,
        )
        after = _keyed(
            effective_tags(resource, proposed_buckets.get(index, []), new_overrides.get(resource_id, []), today),
            keys,
        )
        changed = False
        for lowered, display in keys.items():
            old, new = before.get(lowered), after.get(lowered)
            if (old or {}).get("value") == (new or {}).get("value") and bool(old) == bool(new):
                continue
            changed = True
            bucket = stats.setdefault(
                lowered, {"tagKey": display, "resources": 0, "gained": 0, "lost": 0, "valueChanged": 0}
            )
            bucket["resources"] += 1
            if old is None:
                bucket["gained"] += 1
            elif new is None:
                bucket["lost"] += 1
            else:
                bucket["valueChanged"] += 1
            if len(impact["sample"]) < sample_limit:
                impact["sample"].append(
                    {
                        "resourceId": resource["resourceId"],
                        "name": resource.get("name") or "",
                        "resourceGroup": resource.get("resourceGroup") or "",
                        "tagKey": display,
                        "before": {"value": old["value"], "source": old["source"]} if old else None,
                        "after": {"value": new["value"], "source": new["source"]} if new else None,
                    }
                )
        if changed:
            impact["resourcesChanged"] += 1
            monthly_cost = resource.get("monthlyCost")
            if monthly_cost is None:
                impact["changedWithoutCost"] += 1
            else:
                impact["changedMonthlyCost"] += float(monthly_cost)
    impact["changedMonthlyCost"] = round(impact["changedMonthlyCost"], 2)
    impact["byDimension"] = sorted(stats.values(), key=lambda item: (-item["resources"], item["tagKey"].lower()))
    return impact
