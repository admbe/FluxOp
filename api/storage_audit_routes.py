"""Reader routes for the dormant storage audit (docs/DORMANT-STORAGE.md).

``GET /api/reports/storage-audit`` returns the newest run with its findings;
``/export`` is the same rows as CSV or XLSX through the governed export.

No ``from __future__ import annotations``: FastAPI resolves these signatures
at import time.
"""
from typing import Any

from fastapi import APIRouter, Depends, Query

from . import storage_audit as audit
from . import storage_audit_store as store
from .auth import require_reader

router = APIRouter()

EXPORT_FIELDS = [
    "name", "resourceType", "status", "cost30", "costAnnualized", "sizeGiB",
    "subscriptionName", "resourceGroup", "region", "sku", "evidence",
    "missingEvidence", "action", "createdAt", "resourceId",
]
GIB = 1024 ** 3


def _main() -> Any:
    from . import main

    return main


def _rows(database: Any, status: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    run = store.latest_run(database)
    if run is None:
        return None, []
    return run, store.findings(database, run["runId"], status=status)


def _safe_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _export_row(item: dict[str, Any]) -> dict[str, Any]:
    cost = _safe_float(item.get("cost30"))
    size = _safe_float(item.get("sizeBytes"))
    return {
        **item,
        "costAnnualized": round(cost * 365 / 30, 2) if cost is not None else None,
        "sizeGiB": round(size / GIB, 1) if size else None,
    }


@router.get("/api/reports/storage-audit")
def storage_audit_report(
    status: str = Query(default="", pattern="^(dormant|suspect|live|)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """The newest audit: every resource classified, with its evidence."""
    database = _main().database
    run, rows = _rows(database, status)
    if run is None:
        return {
            "status": "not_collected",
            "message": "No storage audit has run yet. Run the flux-storage-audit WebJob or `python -m api.jobs storage-audit`.",
        }
    return {
        "status": "ok",
        "run": run,
        "summary": audit.summarize(rows if not status else store.findings(database, run["runId"])),
        "findings": [_export_row(item) for item in rows],
        "method": {
            "dormant": "Positive evidence only: no traffic in the window, nothing references it, and capacity checked in all four storage services.",
            "suspect": "No traffic but evidence is incomplete - the missing evidence is named per row.",
            "live": "In use, or something points at it. Recorded so the next audit does not re-open it.",
            "caveats": "Premium accounts report transactions per service, so an account-scope zero is not idleness. Site Recovery seed and replica disks are unattached by design and count as live while their source VM exists.",
        },
    }


@router.get("/api/reports/storage-audit/export")
def storage_audit_export(
    status: str = Query(default="", pattern="^(dormant|suspect|live|)$"),
    format: str = Query(default="csv", pattern="^(csv|xlsx)$"),
    _: dict[str, Any] = Depends(require_reader),
) -> Any:
    """The audit's rows as CSV or XLSX, with the evidence for each verdict."""
    main = _main()
    run, rows = _rows(main.database, status)
    return main._tabular_export(
        EXPORT_FIELDS,
        [_export_row(item) for item in rows],
        "flux-storage-audit",
        format,
        filters={"status": status or "all"},
        metadata={
            "run": (run or {}).get("runId", ""),
            "collected": (run or {}).get("completedAt", ""),
            "dormantCost30d": (run or {}).get("dormantCost30d", ""),
        },
    )
