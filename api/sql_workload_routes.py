"""HTTP routes for Reports > SQL and the SQL workload tag seed.

Reader routes: ``GET /api/reports/sql-workloads`` and its XLSX export.
Admin route: ``POST /api/admin/virtual-tags/seed/sql-workload`` (dry run by
default; ``?apply=true`` applies through the audited configuration import).
api.main includes this router ahead of its /api catch-all; the database is
looked up on api.main per request so tests can patch it.

No ``from __future__ import annotations``: FastAPI resolves these signatures
at import time.
"""
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .auth import require_admin, require_reader
from .cost_fields import COST_FIELDS_OPENAPI_NOTE
from .sql_workload_export import build_sql_workload_workbook, workbook_filename
from .sql_workload_report import build_report
from .sql_workload_seed import seed_sql_workload_tag
from .virtual_tags_config import VirtualTagConfigConflict, VirtualTagConfigError

router = APIRouter()

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _main() -> Any:
    from . import main

    return main


@router.get("/api/reports/sql-workloads", description=COST_FIELDS_OPENAPI_NOTE)
def sql_workloads_report(_: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    """Every SQL workload in current inventory with cost, licence, right-sizing,
    disk-tiering, on-hours and opportunity data joined on."""
    return build_report(_main().database)


@router.get("/api/reports/sql-workloads/export")
def sql_workloads_export(_: dict[str, Any] = Depends(require_reader)) -> Response:
    content = build_sql_workload_workbook(build_report(_main().database))
    return Response(
        content=content,
        media_type=_XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{workbook_filename(date.today())}"'},
    )


@router.post("/api/admin/virtual-tags/seed/sql-workload")
def seed_sql_workload(
    apply: bool = Query(default=False),
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Create or refresh the ``workload = SQL`` virtual tag from the classifier.

    Without ``apply`` this is a dry run: the classification counts and the
    import diff, nothing written. With ``apply=true`` the same document goes
    through the atomic, audited configuration import (merge mode).
    """
    main = _main()
    try:
        return seed_sql_workload_tag(main.database, actor=main._principal_actor(session), apply=apply)
    except VirtualTagConfigConflict as error:
        raise HTTPException(status_code=409, detail={"message": str(error), "conflicts": error.conflicts}) from error
    except VirtualTagConfigError as error:
        raise HTTPException(status_code=422, detail={"message": str(error), **error.problems.as_dict()}) from error
