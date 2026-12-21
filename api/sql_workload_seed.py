"""Seed the ``workload = SQL`` virtual tag from the SQL workload classifier.

``seed_sql_workload_tag`` runs the classifier over current inventory, takes the
shipped configuration ``config/virtual-tags/sql-workload.json`` (dimensions and
the rules the engine can express) and adds ``imported`` overrides for what the
rules cannot reach:

- ``workload = SQL`` for VMs that are SQL only through a SqlVirtualMachine
  registration or a MicrosoftSQLServer image (no ``*sql*`` name) and for the
  disks and NICs attached to a SQL VM;
- ``sql-edition`` and ``sql-licence`` for SQL VMs, SQL IaaS registrations and
  Arc SQL instances, so the report and showback can slice by them.

The document then goes through the ordinary configuration import: a dry run
first (validation, diff, impact) and, when asked, the atomic audited apply in
merge mode. Merge never removes anything, the rules carry fixed ``ruleId``s and
overrides upsert by resource + key, so running the seed again is a no-op until
inventory changes. Manual overrides outrank the seed's imported ones.
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import sql_workloads as sqlw
from .sql_workload_report import load_inventory_rows

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "virtual-tags" / "sql-workload.json"
SOURCE_NAME = "sql-workload.json"
# One definition, shared with the classifier that reads them back.
WORKLOAD_KEY = sqlw.WORKLOAD_TAG_KEY
WORKLOAD_VALUE = sqlw.WORKLOAD_TAG_VALUE
EDITION_KEY = "sql-edition"
LICENCE_KEY = "sql-licence"
OVERRIDE_SOURCE = "imported"
NOTE_PREFIX = "Flux SQL workload seed"

_DETAIL_KINDS = ("sql_vm", "sql_vm_registration", "arc_sql_instance")


def load_shipped_config(path: Path | None = None) -> dict[str, Any]:
    """The shipped configuration; a missing file is a packaging defect, reported as such."""
    target = Path(path or CONFIG_PATH)
    if not Path(target).exists():
        raise FileNotFoundError(
            f"Shipped virtual tag configuration is not deployed: {target}. The deploy "
            "package must stage the config/ directory (deploy.yml, Stage step)."
        )
    with target.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _override(resource_id: str, key: str, value: str, note: str) -> dict[str, Any]:
    return {
        "resourceId": resource_id.lower(),
        "tagKey": key,
        "tagValue": value,
        "source": OVERRIDE_SOURCE,
        "note": f"{NOTE_PREFIX}: {note}",
    }


def build_seed_document(
    rows: Iterable[Mapping[str, Any]],
    classifications: Mapping[str, Mapping[str, Any]],
    *,
    config: Mapping[str, Any] | None = None,
    existing_overrides: Iterable[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The import document (shipped config + overrides) and the classification counts.

    Overrides are keyed by resource + dimension whatever their source, so an
    import would replace a manual override with the seed's imported one.
    ``existing_overrides`` (the current configuration's) lets the seed leave
    every manually set pair alone; they are counted as ``manualKept``.
    """
    config = dict(config or load_shipped_config())
    by_id = {sqlw.resource_id_of(row).lower(): row for row in rows}
    manual = {
        (str(item.get("resourceId") or "").lower(), str(item.get("tagKey") or ""))
        for item in existing_overrides
        if str(item.get("source") or "") == "manual"
    }
    overrides: list[dict[str, Any]] = []
    kinds: Counter[str] = Counter()
    rule_covered = 0
    workload_overrides = 0
    edition_overrides = 0
    licence_overrides = 0
    manual_kept = 0
    vm_signals: Counter[str] = Counter()

    def add(key: str, tag_key: str, value: str, note: str) -> bool:
        nonlocal manual_kept
        if (key, tag_key) in manual:
            manual_kept += 1
            return False
        overrides.append(_override(key, tag_key, value, note))
        return True

    for key in sorted(classifications):
        classification = classifications[key]
        row = by_id.get(key)
        if row is None:
            continue
        kind = str(classification.get("kind") or "")
        kinds[kind] += 1
        if kind == "sql_vm":
            for signal in classification.get("signals") or []:
                vm_signals[signal] += 1
        if sqlw.rule_reachable(row, classification):
            rule_covered += 1
        else:
            signals = ", ".join(classification.get("signals") or [])
            if kind == "sql_vm_dependency":
                note = f"attached to SQL VM {classification.get('sqlVmId', '')}"
            else:
                note = f"SQL VM by {signals}"
            if add(key, WORKLOAD_KEY, WORKLOAD_VALUE, note):
                workload_overrides += 1
        if kind in _DETAIL_KINDS:
            edition = str(classification.get("edition") or "")
            licence = str(classification.get("licence") or "")
            if edition and add(key, EDITION_KEY, edition, f"{kind} edition"):
                edition_overrides += 1
            if licence and add(key, LICENCE_KEY, licence, f"{kind} licence"):
                licence_overrides += 1
    document = {
        "format": config.get("format", "flux.virtual-tags.config"),
        "schemaVersion": config.get("schemaVersion", 1),
        "dimensions": list(config.get("dimensions") or []),
        "rules": list(config.get("rules") or []),
        "overrides": overrides,
    }
    counts = {
        "total": sum(kinds.values()),
        "byKind": {kind: kinds.get(kind, 0) for kind in sqlw.KINDS},
        "ruleCovered": rule_covered,
        "overrideCovered": workload_overrides,
        "sqlVms": {
            "total": kinds.get("sql_vm", 0),
            "byRule": vm_signals.get("name", 0),
            "byOverride": kinds.get("sql_vm", 0) - vm_signals.get("name", 0),
            "signals": {signal: vm_signals.get(signal, 0) for signal in ("registration", "image", "name")},
        },
        "overrides": {
            "workload": workload_overrides,
            "edition": edition_overrides,
            "licence": licence_overrides,
            "manualKept": manual_kept,
            "total": len(overrides),
        },
        "rules": len(document["rules"]),
        "dimensions": len(document["dimensions"]),
    }
    return document, counts


def seed_sql_workload_tag(
    database: Any, *, actor: str, apply: bool = False, config_path: Path | None = None
) -> dict[str, Any]:
    """Dry-run (always) and optionally apply the SQL workload tag configuration.

    Returns the classification counts, the dry run's verdict and, after an
    apply, the change-set id. A second run finds nothing to change.
    """
    rows = load_inventory_rows(database)
    classifications = sqlw.classify_estate(rows)
    existing = database.virtual_tag_config_document(["overrides"]).get("overrides") or []
    document, counts = build_seed_document(
        rows, classifications, config=load_shipped_config(config_path), existing_overrides=existing
    )
    content = json.dumps(document, ensure_ascii=False).encode("utf-8")
    dry = database.virtual_tag_config_dry_run(content, fmt="json", mode="merge", source_name=SOURCE_NAME)
    result: dict[str, Any] = {
        "sourceName": SOURCE_NAME,
        "mode": "merge",
        "classified": counts,
        "dryRun": {
            "valid": bool(dry.get("valid")),
            "hasChanges": bool(dry.get("hasChanges")),
            "summary": dry.get("summary") or {},
            "impact": dry.get("impact"),
            "errors": dry.get("errors") or [],
            "warnings": dry.get("warnings") or [],
        },
        "applied": False,
        "changeSetId": None,
        "applySummary": {},
    }
    if apply and dry.get("valid") and dry.get("hasChanges"):
        applied = database.apply_virtual_tag_config(
            content,
            fmt="json",
            mode="merge",
            source_name=SOURCE_NAME,
            actor=actor,
            base_fingerprint=dry["baseFingerprint"],
            expected_plan_fingerprint=dry["planFingerprint"],
        )
        result.update(
            applied=bool(applied.get("applied")),
            changeSetId=applied.get("changeSetId"),
            applySummary=applied.get("summary") or {},
        )
    return result
