"""Reports > Disk tiering endpoints (docs/DISK-TIERING.md).

Both endpoints read the newest stored assessment. Optional threshold query
parameters re-sort the stored records under what-if thresholds, as editing the
workbook's Inputs sheet does; they never change what the job stored.

Deliberately no ``from __future__ import annotations``: FastAPI resolves
these signatures at import time (see the slowapi/postponed-annotations
regression, #30).
"""

from datetime import date
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from .auth import require_reader
from .disk_tiering_export import build_disk_tiering_workbook, workbook_filename
from .disk_tiering_store import build_report

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def build_router(database: Any) -> APIRouter:
    router = APIRouter()

    def report(
        strong_max: Optional[float],
        review_max: Optional[float],
        latency_ms: Optional[float],
        queue_depth: Optional[float],
    ) -> Dict[str, Any]:
        try:
            return build_report(
                database,
                overrides={
                    "strong_max_utilization": strong_max,
                    "review_max_utilization": review_max,
                    "latency_review_ms": latency_ms,
                    "queue_review_depth": queue_depth,
                },
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @router.get("/api/reports/disk-tiering")
    def disk_tiering_report(
        strong_max: Optional[float] = Query(default=None, alias="strongMax", ge=0, le=1),
        review_max: Optional[float] = Query(default=None, alias="reviewMax", ge=0, le=1),
        latency_ms: Optional[float] = Query(default=None, alias="latencyMs", gt=0, le=100000),
        queue_depth: Optional[float] = Query(default=None, alias="queueDepth", gt=0, le=10000),
        _: Dict[str, Any] = Depends(require_reader),
    ) -> Dict[str, Any]:
        return report(strong_max, review_max, latency_ms, queue_depth)

    @router.get("/api/reports/disk-tiering/export")
    def disk_tiering_export(
        strong_max: Optional[float] = Query(default=None, alias="strongMax", ge=0, le=1),
        review_max: Optional[float] = Query(default=None, alias="reviewMax", ge=0, le=1),
        latency_ms: Optional[float] = Query(default=None, alias="latencyMs", gt=0, le=100000),
        queue_depth: Optional[float] = Query(default=None, alias="queueDepth", gt=0, le=10000),
        _: Dict[str, Any] = Depends(require_reader),
    ) -> Response:
        content = build_disk_tiering_workbook(
            report(strong_max, review_max, latency_ms, queue_depth)
        )
        return Response(
            content=content,
            media_type=XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{workbook_filename(date.today())}"'
                )
            },
        )

    return router
